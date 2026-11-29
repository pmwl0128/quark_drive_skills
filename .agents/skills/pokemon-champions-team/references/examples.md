# Minimal Inputs and In-Memory Sessions

Run commands from the installed skill directory (or pass the full path to `scripts/team.py`).

## Inline Inputs and Backward `$ref` Pointers

Pass a JSON array to `python scripts/team.py session session.json` or via stdin with `python scripts/team.py session --spec -`:

```json
[
  {"op": "parse", "file": "candidate.txt", "game_format": "double"},
  {"op": "validate", "file": {"$ref": "/0/result"}, "context": {"format": "double"}},
  {"op": "review", "file": {"$ref": "/0/result"}, "top_k": 8, "view": "summary"}
]
```

- `file`, `context`, `frame_output`, `changes`, `focus`, `opponents`, and `conditions` accept inline JSON objects/lists or file paths directly in memory.
- `{"$ref": "/0/result/..."}` resolves a JSON Pointer into an earlier completed step's full result envelope (`~1` escapes `/`, `~0` escapes `~`). Forward or failed-step references refuse the dependent step without crashing unrelated steps.

## Multi-Candidate Evaluation (`frame` + `slate-evaluate`)

```json
[
  {"op": "frame", "game_format": "double", "context": {"format": "double", "locked": ["Whimsicott"]}},
  {
    "op": "slate-evaluate",
    "file": {
      "context": {"format": "double", "locked": ["Whimsicott"]},
      "teams": [{"format": "double", "pokemon": ["..."]}],
      "frame_bindings": [{"frame_id": {"$ref": "/0/result/skeletons/0/frame_id"}}]
    },
    "frame_output": {"$ref": "/0/result"},
    "top_k": 12,
    "view": "summary",
    "out": "slate-full.json"
  }
]
```

## Non-Destructive Trial Edits (`review` + `try`)

```bash
python scripts/team.py review team.json --top-k 12 --out review-full.json
python scripts/team.py try team.json --changes '[{"slot":1,"set":{"item":"Sitrus Berry","spread":{"hp":32,"def":20,"spd":14}}}]' --out trial-full.json
```

## Compact Fact Views

```bash
python scripts/team.py diagnose team.json --with-check --top-k 20 --format json --view summary --out diagnosis-full.json
python scripts/team.py select team.json --with-check --format json --view summary --out selection-full.json
python scripts/team.py topmeta --game-format double --scope high --view summary --summary-limit 10 --out high-full.json
python scripts/team.py counters Garchomp --game-format single --top-n 30 --format json --view summary --out counters-full.json
```
