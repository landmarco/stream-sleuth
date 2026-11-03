# Phase 2: neural audio fingerprinting (documented, not yet built)

The WXDU library is ~3 TB / ~300-400k tracks. The Phase 1 landmark matcher
(pair/quad spectral hashing) is deliberately index-shaped so a neural
matcher can sit behind the same GraphQL schema. This file records why a
neural matcher is the long-term answer, what it will look like, and what
must happen first. Status: **planned, on a separate branch, needs corpus
access** (`feature/neural-fingerprint`).

## Why

- Row-count math: at ~5-10k rows/track the landmark table is 1.5-4B rows at
  full library size - loadable in partitioned Postgres but painful to
  rebuild, and the phase-1 benchmark produces the real density to project.
- The Shazam study motivates the upgrade: their failure modes (vinyl,
  pitch-shifted mixes, reverb/drones, degraded audio) are exactly what
  contrastive augmentation simulates.
- Storage: ~1-2 s embedding segments at 128 dims over 400k tracks is ~100-
  200M vectors; a compressed Faiss/pgvector index (5-15 GB) beats any SQL
  hash table at that scale, and recall degrades gracefully under noise.

## Basis

Chang, Lee, Park, Lim, Lee, Ko, Han. "Neural Audio Fingerprint for
High-specific Audio Retrieval based on Contrastive Learning." ICASSP 2021.
arXiv:2010.11910. MIT-licensed official code + released datasets
(mimbres/neural-audio-fp; 11 GB mini / 443 GB full).

Key properties:

- Self-supervised: positives are two random offsets of the same track plus
  degradations (noise, room/mic impulse responses, time offset jitter);
  negatives are everything else. No labels needed - the WXDU library is the
  training data.
- Trained network (~few dozen MB) embeds short segments; inference is
  fast enough for live stream recognition on modest hardware.
- Matching = maximum inner product search over the segment embedding table
  with a fine-grained verification step.

## Training data and compute (from the paper)

The ICASSP recipe is deliberately small. The authors' main result trains
on **10,000 songs, 30 s clips each (~83 h of audio)** - a subset of FMA
medium - and the released reproduction kit (mimbres/neural-audio-fp)
packages that as an 11 GB "mini" dataset (443 GB full). Hyperparameters
from the paper:

- encoder: convolutional (ResNet-lineage) with 1024-dim hidden state,
  fingerprint dims 64 or 128, input mel-spectrogram band 300-4000 Hz,
  segments {1 s window, 0.5 s hop} or {2 s, 1 s}
- batch size 120 / 320 / 640 (larger = better; 11 GB VRAM takes 320,
  24 GB takes 640, 32+ GB can take 1280); 100 epochs, learning rate
  1e-4 x N/640 with cosine decay to 1e-7, temperature tau = 0.05
- contrastive positives = random offsets of the same track with noise and
  room/microphone impulse-response distortions; negatives = everything
  else in the batch
- **compute: ~30 h on a single NVIDIA RTX 6000 (24 GB)**: that is the
  entire main training run from scratch

Implications for us:

- The ~83 h recipe is the floor to reproduce the paper's numbers; more
  data makes recall better but is not required to get a working model.
  WXDU has 300-400k tracks - either fine-tune the released checkpoint on
  a library subset, or randomly sample ~10-30k tracks for a scratch run.
- Storage and search are the real scale problem, not training: 100-200M
  embeddings need a compressed Faiss/pgvector index (see Plan step 4).

### Can a Mac Studio train it?

Roughly yes, with two conditions:

- **Software**: the released code is TensorFlow 2.2-2.5 (2021) and the
  tensorflow-metal fork is stale; the practical path on Apple silicon is
  the PyTorch port (Plan step 2b) trained on the MPS backend.
- **Speed**: the conv encoder is MPS-friendly. A Mac Studio (M2
  Ultra / M4-class, 64-192 GB unified memory) is ~2-4x slower per step
  than a 4090 but has effectively unbounded batch capacity (640+ easily).
  Expect the paper's 30 RTX-6000-hours in roughly 1-3 days of wall clock
  - fine for a one-off training or fine-tuning run; not the box for
    repeated 443 GB-scale experiments (weeks) or fast iteration curves.
- Faiss search runs CPU-side regardless (no GPU in the Mac Studio
  path); that is fine - at this scale search is SSD/RAM-bound anyway,
  and the index build is a maintenance-window job per the ops notes.

So: for a fine-tune or paper-scale run, yes. For an iteration treadmill
or the full-scale corpus, rent a GPU box (a 24 GB card reproduces the
paper config at batch 640).

## Runtime cost after training

Training is the expensive half; inference is not. A trained model is a
few-dozen-MB conv encoder, and a live query is two cheap steps:

1. **Embed the query**: one forward pass of the encoder over a short
   segment (the paper's 1-2 s windows). Order of tens of milliseconds of
   CPU per segment; the authors' own demo ran embed + search inside a
   browser. The WXDU live poll (~5 s of audio every ~25 s) costs on the
   order of 100-200 ms of CPU per cycle - nothing near real-time load.
2. **Nearest-neighbor lookup**: the query embedding is matched against
   the precomputed index of library embeddings (Faiss or pgvector, per
   Plan step 4) with a million-scale index targeted at p99 < 50 ms. If
   pgvector wins the benchmark, this is literally a SQL lookup; either
   way it does not touch the Phase-1 fingerprint hash tables.
3. **Verification** on the top candidate: the existing toleranced
   peak-alignment pass applied to the decoded audio region near the
   candidate offset - already built, cheap.

Two moments do need real (but not real-time) compute after training:

- **Index builds**: HNSW/IVF construction compares vectors globally, so
  each library batch rebuild is a maintenance-window job (the consultant
  review's point about never starving the DJ webUI applies here).
- **Fine-tuning**: when the library's recording quirks drift (new
  mics/rooms for DJ mixes, etc.), re-embedding the affected tracks and
  optionally fine-tuning the model is a batch job, not a service
  operation.

## Plan

1. **Corpus access (blocking, separate effort)**: get the ~3 TB WXDU library
   (or a several-thousand-track subset with the 42 test tracks held out as
   eval) onto a GPU box. Track this as its own task list; the station
   library lives on beachyhead, so NFS/rsync staging or an on-site GPU
   machine decides the shape. Recording enough _negative_ variety (radio
   chatter, PSAs, field recordings) is part of the corpus spec.
2. **Port the model**: the released code is TensorFlow 2.2-2.5 (2021).
   Options: (a) pfann (stdio2016/pfann) PyTorch reimplementation - small,
   unlicensed, low maintenance; (b) fresh PyTorch port of the ICASSP recipe
   (~300 lines: encoder + contrastive loss + augmentations); (c) run the
   released TF code as-is worst case. Prefer (b); verify embedding dims and
   segment length from the released checkpoints first.
3. **Training**: bootstrap with the 11 GB mini dataset to validate the
   pipeline, then train on WXDU audio. 11 GB+ VRAM GPU, batch 320-1280,
   days not weeks. Hold out (a) the 42 test tracks, (b) WXDU stream clips
   with playlist ground truth, (c) degraded variants - as the eval sets.
4. **Index**: benchmark Faiss (HNSW, PQ/quantized) vs pgvector on the same
   vectors before choosing; target recall@10 >= 95% vs exact search at
   p99 < 50 ms; the "switch at 50-100M vectors" threshold is a starting
   point, not gospel (per the gpt-6.1-sol design review).
5. **Integration**: new store adapter implementing the same interface
   (embedding write + ANN search + verify), new GraphQL field
   `identifyMatch` unchanged on the wire, A/B both matchers on the same
   clips, keep landmark matcher as fallback while confidence is compared.
6. **Ops**: the fingerprint service must rate-limit ingest and run ANN
   index builds in maintenance windows so the DJ webUI never starves
   (consultant review, beachyhead capacity notes).

## Open TODOs

- [ ] Pitch robustness in the landmark matcher: match quad hashes
      tolerantly (each 6-bit ratio within +/-2 steps; the
      `find_matches_tolerant` store query was built for this). Measured
      0/15 on +-3..6% shifts - pair and quad exact equality both break
      under the resampler chain, and the pitch-rescue pass only clears
      verification on tone-test material.
- [ ] Corpus staging plan + access (blocking; separate project/branch)
- [ ] Reproduce ICASSP numbers on the mini dataset with a modern PyTorch port
- [ ] Eval-set definition from test_tracks + WXDU playlist ground truth
- [ ] Faiss vs pgvector benchmark harness on held-out vectors
- [ ] Embedding store adapter + GraphQL A/B field
- [ ] Live-stream mode: recognize every ~20 s against both matchers, log
      agreement (reuse recognizer.py cadence)
- [ ] Score-orientation: verification alignment could also disambiguate
      near-offset ties (the vote-gap gate was removed once verification
      became the gate)

## References

- Chang, Lee, Park, Lim, Lee, Ko, Han. _Neural Audio Fingerprint for
  High-specific Audio Retrieval based on Contrastive Learning_. ICASSP 2021. arXiv:2010.11910.
  - abstract/paper: <https://arxiv.org/abs/2010.11910>
  - official code + released datasets (MIT, TF 2.2-2.5):
    <https://github.com/mimbres/neural-audio-fp>
  - PyTorch reimplementation (drifted from the official recipe, useful
    as a port reference): <https://github.com/stdio2016/pfann>
- Wang, _An Industrial-Strength Audio Search Algorithm_, ISMIR 2003
  (Phase 1 pair hashing):
  <https://www.ee.columbia.edu/~dpwe/papers/Wang03-shazam.pdf>
- Sonnleitner & Widmer, _Robust Quad-Based Audio Fingerprinting_, TASLP
  2015/2016 (Phase 1 quad mode):
  <https://doi.org/10.1109/TASLP.2015.2509248>
- Phase 1 design record with the full signal chain and storage layout:
  [`docs/algorithm.md`](algorithm.md)
