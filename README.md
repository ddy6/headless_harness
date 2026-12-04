# Harness

Harness is a planned Python 3.11+ CLI for running a small team of interactive Codex sessions in a trusted Git repository. Each root keeps its own terminal and native children. The design supports exchanging work between roots and carrying a durable job across a context refresh.

This repository currently contains the project scaffold. The first development milestone is a disposable two-terminal experiment. It will measure whether two active roots can exchange a decision and whether a native reviewer can return its idle parent to an owned job. Host support will be documented from observed results.
