# End-to-end tests

What a user does first, against a real server: it starts, indexes a folder of music, finds it by browsing and by name, and plays it. The server is this checkout's, started through `scripts/dev_run.sh` in a throwaway fakeroot on a free port on `lo`, and stopped at the end even when a test fails. The tests reach it only the way the app does, over its HTTP API and `/queue/ws`, with a simulated renderer on the renderer websocket (`tests/harness/renderer.py`) in place of `kalinka-renderer` and a sound card.

```
make e2e-test
```

Equivalent to `.venv/bin/python -m pytest tests/e2e`. A venv set up by `make dev-setup` is all it needs, and no network: the tests write their own album of short FLAC files, AI search is off, and so are the library's online lookups, the plugin catalog and Jamendo, which would reach past the machine. The server's release check, which has no switch, still asks GitHub at start and only logs a warning when it cannot reach it. A run takes seconds.

They cover the server's version, the library's indexing, browsing, name search and content route, adding to and replacing the queue, play, pause, resume, seek, next, previous and stop with the state the renderer reports coming back as events, the queue surviving the in-app restart `dev_run.sh` carries out, and a renderer that loses its link mid-track or restarts. Every test starts with nothing playing and nothing queued. Once the server stops, its log may hold no ERROR record and no traceback at any level: nothing the tests do is a fault, so a log a user sends for support must not say otherwise. A run that leaves one fails at the last test's teardown, listing them.

On failure the server log tail is attached to the report. The full log stays in the pytest temp directory (`.../kalinka0/var/log/kalinka/server.log`).

The server, the renderer and the queue's event stream come from `tests/harness`, which the system test (`tests/system`) shares.
