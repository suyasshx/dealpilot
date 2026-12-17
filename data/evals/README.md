# How good is the extraction?

16 labelled calls. Rounds: 3 with qwen3:4b extract.v2. Numbers are averages per round, with the lowest and highest round in brackets.

**Labels:** written by Claude Opus 5.5. A person has checked 0 of 16 calls.

## Facts found

|  | Labels | qwen3:4b extract.v2: found | not in the labels |
| --- | --: | --: | --: |
| **One right answer** | 167 | 56% (50-63) | 26.3 (24-28) |
| Frameworks | 23 | 62% (57-65) | 1 (1-1) |
| Budget | 8 | 79% (62-88) | 1.3 (1-2) |
| Deadline | 14 | 40% (36-50) | 9.3 (8-10) |
| Dates of next steps | 34 | 73% (68-76) | 4.7 (4-5) |
| Competitors | 14 | 64% (57-71) | 1.3 (1-2) |
| People | 50 | 51% (40-62) | 0 (0-0) |
| Economic buyer | 15 | 47% (40-60) | 3 (2-4) |
| Champion | 9 | 15% (11-22) | 5.7 (4-7) |
| **Free text** | 190 | 48% (44-52) | 81 (74-87) |
| Pain points | 45 | 40% (36-44) | 11.3 (9-14) |
| Objections | 27 | 31% (26-37) | 12.7 (11-15) |
| Next steps | 48 | 65% (60-71) | 5.3 (3-7) |
| Compelling event | 16 | 83% (75-88) | 2.3 (2-3) |
| Other MEDDPICC fields | 54 | 38% (33-43) | 49.3 (47-53) |
| Stage (in neither total) | 16 | 4% (0-12) | 14.3 (13-15) |

Free text counts as found if its quote comes from the same speaker turn as the label's quote. What is not in the labels there can still be true. The stage row says nothing about a model yet: the labels name the stage of the call itself, our prompt asks for the stage after it.

## What the quote check costs

| Per round | qwen3:4b extract.v2 |
| --- | --: |
| Facts dropped | 71.7 (60-88) |
| - share of all facts | 21% (17-26) |
| - the quote has one or two words | 58.3 (52-66) |
| - the quote is not in the call | 8.7 (7-10) |
| - the quote is shortened with "..." | 4.7 (0-13) |
| - the quote is too long | 0 (0-0) |
| Labelled facts lost that way | 42 (30-54) |
| One right answer: found | 56% (50-63) |
| One right answer: found without it | 79% (78-80) |
| Free text: found | 48% (44-52) |
| Free text: found without it | 50% (48-53) |

## Values nobody would have looked at

An empty CRM field fills itself if the model's confidence is at least 0.85 (`AUTO_APPLY_MIN_CONFIDENCE`). Of the fields that can do that, these have a right and a wrong value:

| Per round | qwen3:4b extract.v2 |
| --- | --: |
| Frameworks and competitors | 17.3 (15-21) |
| - different from the labels | 0.7 (0-1) |
| Deadlines | 13.7 (13-15) |
| - different from the labels | 8.3 (7-10) |
| Dates of the next step | 13.3 (13-14) |
| - different from the labels | 6.3 (5-7) |

Each value is compared with the one that the labels would put into the same field. The CRM has room for one next step, the soonest. So if a model misses that one, the date of a later step counts as different, although it is a real date from the call.

## Failures, time and cost

|  | qwen3:4b extract.v2 |
| --- | --: |
| Answers | 48 |
| - that needed more than one attempt | 0 |
| - without a valid answer in the end | 0 |
| Time per call (median) | 7 min 22 s |
| Cost per call (average) | $0.0000 |

Written by `dealpilot eval report --save` from the raw answers in this folder (`*.jsonl`). The rules behind the numbers, and how `free_text_reading.csv` checks them: ADR-010 in docs/DECISIONS.md.
