# Phase 01 offline tests

Activate the local `~/.quant-v080-venv` with the two packages and pytest installed, then run `bash tests/phase01/run_offline.sh` from the repository root. The script invokes standard pytest and writes its log and JUnit XML under the virtual environment's `phase01-qa/` directory.

The test audit hook permits only loopback sockets and numeric loopback DNS. Public venue names, clocks, CDN addresses and weight headers are simulated. The test driver verifies real loopback TLS without Linux capabilities. The normal operator database is separate from every fixture.

The frozen B2 inputs are read from the local accepted source export and the sealed B1 SQLite example. The oracle overlay routes numerical and journal imports to the installed consolidated core. The append-only case checks the frozen SQLite trigger and Phase 01's authorizer independently.

For the operator, the default rolling request cap is 39 per 60 seconds. The two S2 requests must age out of that window before starting S3 with the default budget. The reset command preserves the archived SQLite file. Its active request and weight windows continue to constrain the next scan until they expire.
