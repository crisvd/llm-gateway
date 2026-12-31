# How AI was used in this repository

This project was built in a pair-programming session with an AI assistant (Claude, Anthropic), working from the repository owner's goals; the commit history declares it with `Co-Authored-By` trailers.

**What the AI did:** proposed the design, wrote the gateway (policy parser, request path, PII masking, reserve-and-settle budget, per-team cache, circuit breaker, providers and the OpenAI-compatible adapter, audit chain, HTTP layer), the seeded workload and the experiments, the tests, the documentation and the CI workflow, ran them, and interpreted what they showed. Several of its own mistakes were caught by its tests or by re-reading its own measurements and are listed in the README.

**What the owner did:** chose the project (a multi-provider LLM gateway), the constraints (zero cost, offline by default, public repository) and reviewed the results.

**What was and was not verified:** the 101 tests run in CI and pass. No real model, provider or network service was called; the simulated providers, prices and workload are inventions of this repository, and the savings report is an illustration of how the mechanisms behave, not a measurement of any real bill or of answer quality.
