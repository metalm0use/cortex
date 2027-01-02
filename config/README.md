# Cortex Deployment Config

## `install.json`

Defaults for `cortex install`, `status` and `remove`: `agents`, `scope`
(`global` or `project`) and `mode` (`wrapper`, `symlink` or `copy`). Flags
override `agents`, and `--project` implies project scope.

`categories` is read by the fallback installer
(`python scripts/install-skills.py --profile-file config/install.json`);
`cortex install` covers everything unless you name skills. Keep machine-local
paths out: this file is shared.

## `model-routing.json`

The team's decision on which model a skill runs on, per agent:

```json
{
  "claude": {
    "thinking": "opus",
    "execution": "haiku",
    "reference": "inherit"
  }
}
```

A skill's routing class is its `model_tier` when set, else its `model_role`.
Values are `opus`, `sonnet`, `haiku`, `fable`, `inherit` or `null`; `inherit`
and `null` keep the session model. Unspecified entries keep the defaults shown,
which also apply when the file is absent. Only the `claude` adapter reads it
today. See `meta/roles` for the rationale.

After editing, run `cortex install`: the change makes affected packages stale.
