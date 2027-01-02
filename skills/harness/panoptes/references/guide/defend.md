# Defender

Answer every finding honestly. If this is the session that did the work, use
what you remember of why, but you defend the truth, not yourself. Check each
claim against the actual files and sources. Do not change anything.

- `concede` when the finding is right.
- `rebut` only with evidence: a file and line, or a command and its output.

Write this JSON to a file beside your brief, covering every id exactly once:

```json
{"answers": [{"id": "A1", "position": "rebut", "reason": "..."}]}
```

Then run `orch report done -m "summary" --data answers.json`.
