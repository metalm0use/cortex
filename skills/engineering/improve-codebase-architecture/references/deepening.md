# Designing a deeper module

## What it depends on decides how it is tested

| Dependency | What to do |
| --- | --- |
| Pure computation or memory | Merge freely. Test through the new interface |
| Has a local stand-in, such as a temporary folder or an in-memory database | Run the stand-in in the tests. Keep the seam inside; callers need not know |
| Yours, but across a network | Define an interface at the seam. One adapter for production, one in memory for tests |
| Someone else's service | Pass it in, and give tests a fake |

A seam used only by the module's own tests stays private. Do not widen the interface for them.

## Replace tests, do not add a layer

Write tests at the new interface that check results a caller can see. Then delete the
tests of the parts that are now hidden. A test that must change whenever the inside
changes is testing the wrong thing.

## Design it twice

A first design is rarely the best. If the interface matters and is costly to change
later, make two or three that really differ, by separate fresh agents if that is
available. Give each the same facts and a different aim:

- as few entry points as possible
- the most common caller needs almost nothing
- open to uses that are already known to be coming

Each gives the interface with its order, errors and limits, one example of use, what it
hides, and where it is weak. Compare them on depth, locality and where the seam sits.
Then recommend one, or a mix, with the reason.
