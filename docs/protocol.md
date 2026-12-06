# Whisper Flow wire protocol

**Protocol version: 1.** `GET /ready` reports it as `protocol_version`. Clients should check it
before opening a session and refuse to run on a version they don't know. Any breaking change to
this document bumps `PROTOCOL_VERSION` in [whisperflow/\_\_init\_\_.py](../whisperflow/__init__.py).
Additive changes (new optional fields or messages) do not.

## HTTP

### `GET /ready`

```json
{
  "status": "ok",
  "version": "1.4.0",
  "protocol_version": 1,
  "models": ["tiny.en.pt"],
  "model_loaded": true,
  "active_sessions": 0
}
```

`models` lists the model files a session may choose (see [Models](#models)).

### `POST /transcribe_pcm_chunk`

Multipart form: `model_name` (required), `files` (one PCM file, required), and `prompt`
(optional vocabulary prompt). It returns Whisper's result. An unknown model or an invalid prompt
returns `400`, and an upload over `WF_MAX_UPLOAD_BYTES` returns `413`.

## WebSocket `/ws`

### Authentication and admission

If the server sets `WF_API_KEY`, send it in the `x-api-key` header, on both HTTP and WebSocket.

| Close code | Meaning |
| :--------- | :------ |
| `1008` | Missing or wrong API key |
| `1013` | Server is at `WF_MAX_SESSIONS` |
| `4000` | `start` frame with invalid options; the close reason says which |
| `4001` | Audio backlog full: the client sent audio faster than it could be transcribed |

### Client → server

**Binary frames** carry audio: 16 kHz, mono, signed 16-bit little-endian PCM. Frames may be any
length; 1024 samples (2048 bytes) per frame is the default the bundled clients use.

Audio waits in a queue until it is transcribed. If transcription falls behind and the queue
reaches `WF_MAX_WINDOW_CHUNKS` frames or `WF_MAX_QUEUED_BYTES` bytes (default 8 MiB, about
4 minutes of audio), the server closes the socket with `4001`. The frame that hit the limit
and any audio still queued are discarded.

**Text frames** carry JSON control messages:

| Message | Effect |
| :------ | :----- |
| `{"type": "start", "model": "tiny.en.pt", "language": "en", "prompt": "useMemo getUserById"}` | Session options. Every field is optional; send it before any audio |
| `{"type": "flush"}` | Transcribe all audio sent so far and send it as a final result |
| `{"type": "stop"}` | Same as `flush`, then close the socket normally (`1000`) |

`start` options:

- `model`: a name from `GET /ready` `models`. The default is the server's `WF_MODEL`.
- `language`: a Whisper language code such as `en` or `de`. The default is `en`. English-only
  (`*.en`) models ignore it.
- `prompt`: vocabulary passed to Whisper as `initial_prompt`, to bias spelling of identifiers,
  product names and jargon. At most `WF_MAX_PROMPT_CHARS` characters (default 800; Whisper only
  uses roughly the last 224 tokens). Omit it or send `""` for no prompt.
- `result`: `"full"` (the default) sends Whisper's whole result as `data`; `"text"` sends only
  `{"text": ...}`. Clients that read only the transcript save serialization and bandwidth,
  which matters most for a remote server.

A malformed or unknown control message gets `{"type": "error", "message": "invalid control"}`
and the session continues. Clients that send only binary frames work without any control
messages. Closing the socket without `stop` discards audio not yet transcribed.

### Server → client

```json
{ "is_partial": true, "data": { "text": " Reality is created", "segments": [], "language": "en" }, "time": 412.5 }
```

- `data` is Whisper's result; `text` is the transcript of the current segment so far, including
  its committed words (see below). `segments` cover only the uncommitted audio, and their
  timestamps are relative to the start of that audio.
  With the `start` option `"result": "text"`, `data` is only `{ "text": ... }`.
- `time` is the processing time of this result in milliseconds.
- **Partials are not monotonic.** Each partial replaces the previous one for the same segment;
  words can change or disappear. Clients must hold a pending range and replace it, never append.
  Commit text only when `is_partial` is `false`.
- After a final, the next result belongs to a new segment.

### Committed prefix

Re-transcribing a whole segment every cycle gets slower as the segment grows. Once a segment's
uncommitted audio reaches `WF_COMMIT_AFTER_MS` (default 4000), the server asks Whisper for word
timestamps. Words that two consecutive partials agree on (ignoring case and punctuation) are
**committed**: their audio is dropped from the window, and their text is kept and sent at the
start of every later partial and the final. Words ending within `WF_COMMIT_MARGIN_MS` (default
1000) of the newest audio are never committed, and at least one word always stays uncommitted.
The committed text is also passed to Whisper as context, after the session's `prompt`.

For clients this means the committed start of a long segment stops changing. Partials are still
not monotonic after it, so the pending-range rule above is unchanged. `WF_COMMIT_PREFIX=0` turns
committing off.

### Pacing

By default the server re-transcribes the current segment every cycle, whether or not new audio
arrived. `WF_MIN_NEW_AUDIO_MS=250` transcribes only once that much new audio arrived, and skips
cycles whose new audio is all silence: those can't change the transcript, and silence ends the
segment anyway. With a real-time microphone this halves the transcriptions per session, so more
sessions fit on one replica.

### When a segment becomes final

A segment is sent with `is_partial: false` when the first of these happens:

1. **Silence.** Speech is followed by `WF_SILENCE_MS` (default 600) of silence. A chunk is silent
   when every sample is below `WF_SILENCE_THRESHOLD` (default 500). The final arrives within one
   transcription cycle of the pause.
2. **Stable text.** The transcript, ignoring case and punctuation, stays unchanged over
   `WF_SILENCE_MS` of new audio, or over repeated transcriptions of the same audio. A pause
   between words doesn't end a segment, even when no new word was recognized in it.
3. **Window cap.** The segment reaches `WF_MAX_WINDOW_CHUNKS` frames (default 1000, about 64 s at
   1024-sample frames). It is sent as a final and a new segment starts, so no audio is dropped.
4. **`flush` / `stop`** from the client.

With `WF_VAD=silero` (`pip install whisperflow[vad]`), a loud chunk also counts as silent when
the [Silero](https://github.com/snakers4/silero-vad) voice detector hears no speech in it, so
background noise such as a fan no longer keeps a segment open or gets transcribed. Each session
gets its own detector (about 2 MB, 0.3 ms per chunk on CPU). Keep `WF_SILENCE_MS` at 600: shorter
values split sentences at short pauses.

Audio that contains only silence is not transcribed. Before speech starts, at most
`WF_SILENCE_MS` of lead-in audio is kept. Set `WF_SILENCE_THRESHOLD=0` to treat all audio as
speech, for example with very quiet input.

## Models

The server loads models from [whisperflow/models/](../whisperflow/models/). Only `tiny.en.pt` is
bundled. To add one, download a Whisper checkpoint (for example `base.en.pt` or `small.en.pt` from
the URLs in `whisper._MODELS`) into that directory. It then appears in `GET /ready` `models`.
Models load on first use and stay in memory. At startup the server loads `WF_MODEL`, plus any
in `WF_PRELOAD_MODELS` (comma-separated), so sessions that pick them don't wait for a load. It
then runs each loaded model once (`WF_WARMUP=0` skips this) so the first session doesn't pay for
lazy initialization: GPU kernels, and compiling whisper's word alignment, which otherwise adds
about 0.5 s to the first call with word timestamps.

`WF_BACKEND` picks the inference engine. Each lists and loads only its own model format from
that directory, and `WF_MODEL` must name one of them:

| `WF_BACKEND` | Engine | Model in `whisperflow/models/` | Install |
|---|---|---|---|
| `whisper` (default) | openai-whisper on PyTorch (fp16 on CUDA) | `*.pt` checkpoint | included |
| `whispercpp` | whisper.cpp (Metal on Apple Silicon) | `ggml-*.bin` file | `pip install whisperflow[whispercpp]` |
| `faster-whisper` | CTranslate2 (fp16 on CUDA, int8 on CPU) | CTranslate2 model directory | `pip install whisperflow[faster-whisper]` |

For example, `WF_BACKEND=whispercpp WF_MODEL=ggml-tiny.en.bin` after downloading
`ggml-tiny.en.bin` from the whisper.cpp model releases.

### Choosing a model

Measured on an Apple Silicon CPU with the LibriSpeech test clip (`tests/resources`). "Noisy" adds
white noise (σ = 700) to it. "Window" is one call on a 2.5 s window, a typical partial; with
words, the call that committing makes once a segment passes `WF_COMMIT_AFTER_MS`.

| Model | Backend | Size | WER clean / noisy | Window | Window + words |
|---|---|---|---|---|---|
| `tiny.en.pt` (bundled) | `whisper` | 72 MB | 0.00 / 0.25 | 113 ms | 215 ms |
| `base.en.pt` | `whisper` | 138 MB | 0.00 / 0.07 | 267 ms | 487 ms |
| `ggml-tiny.en.bin` | `whispercpp` | 74 MB | 0.00 / 0.21 | 92 ms | 97 ms |
| `ggml-tiny.en-q5_1.bin` | `whispercpp` | 30 MB | 0.00 / 0.32 | 88 ms | 91 ms |
| `ggml-base.en-q5_1.bin` | `whispercpp` | 56 MB | 0.00 / 0.07 | 149 ms | 160 ms |
| `ggml-small.en-q5_1.bin` | `whispercpp` | 181 MB | 0.00 / 0.04 | 424 ms | 430 ms |
| `tiny.en` (CTranslate2) | `faster-whisper` | 75 MB | 0.00 / 0.21 | 169 ms | 181 ms |
| `distil-small.en` (CTranslate2) | `faster-whisper` | 324 MB | 0.00 / 0.14 | 731 ms | 793 ms |

- **More accuracy on CPU: `base.en.pt`.** Streamed in real time it kept WER at 0.07 on both the
  clean and the noisy clip, at about 2.5× the time per call of `tiny.en.pt`.
- **whisper.cpp's quantized models** match the PyTorch ones' accuracy per call for half the time
  or less (`ggml-base.en-q5_1.bin` is `base.en` accuracy at near-`tiny.en` speed), but in
  streaming they make up text on very short windows ("The End.", "you", whole invented
  sentences). When such text gets committed, a segment's final is wrong: real-time WER ranged from
  0.07 to 0.59 across runs. Prefer `whisper` for streaming until that is fixed.
- **Distilled models** (`distil-small.en`) are built for GPUs: their smaller decoder doesn't help
  on CPU, where they were the slowest here.

Downloads: `*.pt` from the URLs in `whisper._MODELS`; `ggml-*.bin` from
`https://huggingface.co/ggerganov/whisper.cpp/resolve/main/<file>`; CTranslate2 models from the
`Systran/faster-whisper-*` and `Systran/faster-distil-whisper-*` repositories on Hugging Face.

### Encoder context

Whisper's encoder always processes 30 s of audio, however short the window. With
`WF_BACKEND=whispercpp`, `WF_AUDIO_CTX=1` sizes the encoder to each window instead: its length
plus 1 s, but never under 6 s, since smaller contexts make the decoder repeat itself. It is off
by default; it speeds up short windows and can change the last, still-uncommitted words.

A model instance runs one transcription at a time; Whisper's decoder is not safe to share between
threads. Sessions using the same model take turns. `WF_MODEL_REPLICAS` (default 1) loads that
many copies of each model so that many transcriptions run in parallel, at the cost of memory per
copy. They run on a dedicated pool of `WF_TRANSCRIBE_WORKERS` threads (default 8).

With several `whisper` replicas on CPU, each gets `cores / WF_MODEL_REPLICAS` PyTorch threads
(never more than PyTorch's default), so replicas running at once share the cores instead of each
taking all of them. Replicas add throughput only when the machine has spare compute: on an 8-core
Apple Silicon Mac, `tiny.en` tops out at about 9–10 transcriptions per second however it is split
into replicas, threads or processes.

## Metrics

`WF_METRICS=1` prints a line to stderr for every transcription and every final:

```text
inference audio=2.05s wait=0ms run=144ms rtf=0.07
final after_speech=147ms chars=95
```

`audio` is the window transcribed, `wait` the time spent waiting for a free model replica, `run` the
transcription itself, and `rtf` the real-time factor (`run` / `audio`). `after_speech` is the time
from reading the segment's last speech to sending its final. `./run.sh -benchmark` turns metrics on
and prints their count, mean, p50, p95 and max next to the WER.
