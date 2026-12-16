# How good is the extraction?

16 labelled calls. Rounds: 1 with qwen3:4b extract.v2. Numbers are averages per round, with the lowest and highest round in brackets.

**Labels:** written by Claude Opus 5.5. A person has checked 0 of 16 calls.

## Facts found

|  | Labels | qwen3:4b extract.v2: found | not in the labels |
| --- | --: | --: | --: |
| **One right answer** | 167 | 63% | 28 |
| Frameworks | 23 | 65% | 1 |
| Budget | 8 | 88% | 1 |
| Deadline | 14 | 36% | 10 |
| Dates of next steps | 34 | 76% | 5 |
| Competitors | 14 | 71% | 1 |
| People | 50 | 62% | 0 |
| Economic buyer | 15 | 60% | 3 |
| Champion | 9 | 22% | 7 |
| **Free text** | 190 | 52% | 74 |
| Pain points | 45 | 44% | 11 |
| Objections | 27 | 30% | 11 |
| Next steps | 48 | 71% | 3 |
| Compelling event | 16 | 88% | 2 |
| Other MEDDPICC fields | 54 | 43% | 47 |
| Stage (in neither total) | 16 | 0% | 15 |

Free text counts as found if its quote comes from the same speaker turn as the label's quote. What is not in the labels there can still be true. The stage row says nothing about a model yet: the labels name the stage of the call itself, our prompt asks for the stage after it.

## What the quote check costs

| Per round | qwen3:4b extract.v2 |
| --- | --: |
| Facts dropped | 55 |
| - the quote has one or two words | 47 |
| - the quote is not in the call | 7 |
| - the quote is shortened with "..." | 1 |
| - the quote is too long | 0 |
| Dropped, but in the labels | 30 |
| One right answer: found | 63% |
| One right answer: found without it | 80% |
| Free text: found | 52% |
| Free text: found without it | 53% |

## Values nobody would have looked at

An empty CRM field fills itself if the model's confidence is high enough (`AUTO_APPLY_MIN_CONFIDENCE`). Of the fields that can do that, these have a right and a wrong value:

| Per round | qwen3:4b extract.v2 |
| --- | --: |
| Frameworks and competitors | 21 |
| - not in the labels | 0 |
| Deadlines and dates of next steps | 28 |
| - not in the labels | 14 |

## Failures, time and cost

|  | qwen3:4b extract.v2 |
| --- | --: |
| Answers | 16 |
| - that needed more than one attempt | 0 |
| - without a valid answer in the end | 0 |
| Time per call (median) | 7 min 27 s |
| Cost per call (average) | $0.0000 |

Written by `dealpilot eval report --save` from the raw answers in this folder (`*.jsonl`). The rules behind the numbers, and how `free_text_reading.csv` checks them: ADR-010 in docs/DECISIONS.md.
