Use Cortex for this work.

Before changing files, read:
- `skills/meta/index/SKILL.md`
- `skills/meta/contributing/SKILL.md`

Use relevant skills from the index and name them briefly when they guide
the work. If you learn something reusable, triage it through
`skills/meta/contributing/SKILL.md`: update or create a skill,
or leave it out if it is only session context.

Run the whole test suite with `python tests/run.py` (about 25 minutes; name modules to run only
those). A part it lists as "passed only when alone" is worth a look, not a shrug.

Run `cortex ok` before committing, and `cortex install` after changing skill
source. Without the CLI:

```bash
python skills/meta/scripts/validate.py --fix-generated
python scripts/install-skills.py --action sync --profile-file config/install.json --yes
```
