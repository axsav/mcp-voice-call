# Third-party notices

mcp-voice-call itself is licensed under Apache-2.0 (see `LICENSE`). The images and the models it downloads contain
the software below, each under its own licence. This file is copied into every image at
`/usr/share/doc/mcp-voice-call/THIRD_PARTY_NOTICES.md`.

| Component | Used for | Licence |
|---|---|---|
| faster-whisper | listening (`stt` image) | MIT |
| Whisper weights (OpenAI), as converted for CTranslate2 (`Systran/faster-whisper-<model>`, and `dropbox-dash/faster-whisper-large-v3-turbo` for `large-v3-turbo`) | listening models of the GPU and CPU setups, downloaded on first start | MIT |
| CTranslate2 | runs the listening model (`stt` image) | MIT |
| PyAV (`av`) | a dependency of faster-whisper (GPU and CPU `stt` images; not in the `-intel` one) | BSD-3-Clause; its wheel bundles an FFmpeg build with x264 and x265, which makes that FFmpeg GPL-2.0-or-later, see below |
| Kokoro-82M | speaking model, downloaded on first start | Apache-2.0 |
| kokoro (Python package) | speaking (`tts` image) | Apache-2.0 |
| misaki | text to phonemes for Kokoro (`tts` images; the `-intel` one installs it without the `[en]` extra) | Apache-2.0 |
| num2words | numbers to words for misaki's English (`tts` images, including the Intel one) | LGPL-2.1-or-later |
| soundfile | a dependency of the kokoro package (GPU and CPU `tts` images) | BSD-3-Clause; its wheel bundles libsndfile, LGPL-2.1-or-later, see below |
| spaCy | splits English text into words for misaki (`tts` images) | MIT |
| en_core_web_sm | spaCy's English model, installed in the `tts` images | MIT (its package metadata; its `meta.json` names its training sources: OntoNotes 5, "commercial (licensed by Explosion)", and WordNet 3.0, under the WordNet 3.0 License) |
| phonemizer-fork | calls espeak-ng from misaki, in the same process (`tts` image) | GPL-3.0-or-later |
| espeakng-loader | bundles the espeak-ng library and data that misaki loads (`tts` image) | no licence in its metadata; it ships espeak-ng, GPL-3.0 |
| espeak-ng (Debian package) | installed in the GPU and CPU `tts` images; the speech engine behind the two rows above | GPL-3.0 |
| Silero VAD | finds speech in audio (`server` image) | MIT |
| onnxruntime | runs Silero VAD (`server` image) | MIT |
| PyTorch | runs Kokoro (`tts` images: CUDA build in the GPU image, CPU build in the CPU image; not in the `-intel` image) | BSD-3-Clause |
| OpenVINO (`openvino`) | runs the listening and speaking models (`-intel` `stt` and `tts` images) | Apache-2.0 |
| openvino-genai | runs the Whisper models (`-intel` `stt` image) | Apache-2.0 |
| openvino-tokenizers | the Whisper tokenizer for OpenVINO (`-intel` `stt` image) | Apache-2.0 |
| Intel compute-runtime (`intel-opencl-icd` 26.05.37020.3) | the Intel GPU's OpenCL driver (`-intel` `stt` image) | MIT |
| Intel Graphics Compiler (`intel-igc-core-2`, `intel-igc-opencl-2` 2.28.4) | compiles the GPU code of the OpenCL driver (`-intel` `stt` image) | MIT; it includes LLVM (Apache-2.0), libclc (BSD-3-Clause) and Khronos SPIR-V code (Apache-2.0, MIT-style), listed in `/usr/local/lib/igc2/NOTICES.txt` in the image |
| gmmlib (`libigdgmm12` 22.9.0) | GPU memory management for the driver (`-intel` `stt` image) | MIT |
| ocl-icd (Debian package `ocl-icd-libopencl1`) | the OpenCL loader (`-intel` `stt` image) | BSD-2-Clause |
| Whisper OpenVINO conversions (`OpenVINO/whisper-<model>-int8-ov`) | listening models of the Intel setup, downloaded on first start | Apache-2.0 (base, small, medium, large-v3) and MIT (large-v3-turbo), as their model cards state |
| Kokoro-82M OpenVINO conversion (`OpenVINO/Kokoro-82M-fp16-ov`) | speaking model of the Intel setup, downloaded on first start | Apache-2.0 |
| FastAPI | web framework (all three images) | MIT |
| uvicorn | web server (all three images) | BSD-3-Clause |
| websockets | WebSocket support for uvicorn (`server` image) | BSD-3-Clause |
| httpx | HTTP client (`server` image) | BSD-3-Clause |
| segno | QR code of the link that moves a call to another device (`server` image) | BSD-3-Clause |
| tqdm | progress bars of huggingface_hub (`stt` and `tts` images, including the Intel ones) | MPL-2.0 AND MIT |
| certifi | root certificates for HTTPS downloads (all images) | MPL-2.0 |
| NVIDIA CUDA base image | base of the GPU `stt` image | NVIDIA Deep Learning Container License |

## GPL-3.0 components in the `tts` images

Kokoro (0.9.4) needs `misaki[en]`, which depends on `phonemizer-fork` and `espeakng-loader` (checked in the package
metadata of misaki 0.9.4, phonemizer-fork 3.3.2 and espeakng-loader 0.2.4). The `-intel` `tts` image has no Kokoro
package: it installs misaki 0.9.4 without the `[en]` extra (which would pull PyTorch) and lists the extra's packages
it needs, `phonemizer-fork` and `espeakng-loader` among them, in `requirements.intel.txt`; misaki loads them in the
same process there too. For words outside misaki's dictionary, misaki's `EspeakFallback` calls espeak-ng for English
words outside the dictionary, and espeak-ng also speaks Spanish, French, Italian, Portuguese and Hindi, which Kokoro
has no dictionary for. How each piece is present:

- **phonemizer-fork** (GPL-3.0-or-later): a Python library imported into the same process as Kokoro and the `tts`
  server. Source: the sdist on PyPI (<https://pypi.org/project/phonemizer-fork/>) and upstream
  <https://github.com/bootphon/phonemizer>.
- **espeakng-loader** (the wheel carries no licence field): a Python package whose wheel bundles the espeak-ng shared
  library (`libespeak-ng`) and its data, which misaki loads into the same process through phonemizer-fork. The espeak-ng
  code in it is GPL-3.0. Source: the sdist on PyPI (<https://pypi.org/project/espeakng-loader/>) and
  <https://github.com/thewh1teagle/espeakng-loader>; the espeak-ng source is <https://github.com/espeak-ng/espeak-ng>.
- **espeak-ng** (GPL-3.0), Debian package `espeak-ng`: installed in the GPU and CPU `tts` images by `apt-get` (the
  `-intel` image uses the copy in espeakng-loader only); the `espeak-ng` program and library are available on the
  system. Source: the Debian source package `espeak-ng`, with
  `apt-get source espeak-ng` or <https://sources.debian.org/src/espeak-ng/>, and upstream at
  <https://github.com/espeak-ng/espeak-ng>.

The `tts` images, including the Intel one, also contain num2words (LGPL-2.1-or-later), unmodified, as a separate
Python package that misaki imports to read numbers in English. Source: the sdist on PyPI
(<https://pypi.org/project/num2words/>) and <https://github.com/savoirfairelinux/num2words>.

The GPU and CPU `tts` images also contain soundfile, whose wheel bundles the libsndfile library (LGPL-2.1-or-later),
unmodified, with the notices of the libraries built into it in the wheel's `licensing/license_notes.md`. Source:
<https://github.com/libsndfile/libsndfile> and <https://github.com/bastibe/python-soundfile>.

mcp-voice-call's own code is Apache-2.0 and is not part of any of these packages.

## GPL-2.0 components in the GPU and CPU `stt` images

faster-whisper depends on PyAV (`av`, BSD-3-Clause). PyAV's binary wheel bundles FFmpeg libraries built together with
the x264 and x265 encoders (both GPL-2.0-or-later), so the FFmpeg in it is under GPL-2.0-or-later, next to other
libraries under their own licences (listed in the wheel's `av.libs` folder and its `sboms/auditwheel.cdx.json`).
mcp-voice-call does not call PyAV: the server sends audio as plain samples, and faster-whisper imports PyAV for its
own file decoding. The libraries are unmodified. Source: <https://github.com/PyAV-Org/PyAV>, the build of the
bundled libraries at <https://github.com/PyAV-Org/pyav-ffmpeg>, and FFmpeg at <https://ffmpeg.org/download.html>.
The `-intel` `stt` image has no faster-whisper and no PyAV.

## NVIDIA CUDA base image

The GPU `stt` image is built on `nvidia/cuda`, which is distributed under the NVIDIA Deep Learning Container License:
<https://developer.nvidia.com/ngc/nvidia-deep-learning-container-license>.

The `-cpu` images are not built on the CUDA base image. The amd64 `stt` image still holds the small cuDNN loader and
CUDA runtime that the CTranslate2 wheel bundles; they are unused on the CPU and fall under the NVIDIA licences.
The GPU `tts` image holds the NVIDIA CUDA libraries that its CUDA build of PyTorch installs (the `nvidia-*` Python
packages), under NVIDIA's licences. The `-intel` images hold no NVIDIA software.

## Caddy (network version)

The optional `compose.network.yaml` runs the official `caddy` image (Apache-2.0, <https://github.com/caddyserver/caddy>)
as the network proxy and local certificate authority. Only the image is used: none of its code is part of
mcp-voice-call's own images.

## Other packages

The images also hold the dependencies of the packages above (see the requirements files of each speech service and
`uv.lock` of the server), each under its own licence; the ones we found that are not permissive are named in this file. Each image is also
built on a Debian or Ubuntu base image and a Python runtime (PSF licence), whose system packages (the C library under
LGPL, the shell and core utilities under GPL, and others) keep their own licences and notices under
`/usr/share/doc` in the image.
