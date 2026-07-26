# Ranking rubric

## Title-and-abstract triage (0-100)

- `topic_fit` (0-50): Direct fit to the user's topic and task, supported by the title and abstract.
- `transferability_potential` (0-30): Likely reuse value for the user's goal, supported by the title and abstract.
- `abstract_specificity` (0-20): How concretely the abstract states its method, evidence, results, or limitations.

Score every metadata identity and record `metadata_score`, all component scores, a concise reason, and uncertainty. Use only title and abstract as scientific evidence. Do not award points for venue prestige, recency, identifiers, code/data links, or full-text availability; retain those fields only for identity, coverage reporting, and deterministic tie inspection.

Sort all scored records and shortlist the requested count, defaulting to 100. Use low scores and explicit reasons for exclusions instead of omitting records; the backend requires complete score coverage.

## Full-text ranking (0-20)

- `match_score` (0-10): Direct relevance to the research question, interests, and constraints.
- `transferability_score` (0-10): Practical reuse value of methods, mechanisms, experiments, or evaluation designs.

Set `final_score` to the exact sum. Also record confidence, decisive full-text evidence, limitations, and `borrowable_elements`; these explain the score without adding hidden ranking dimensions.

Create one evidence card for every successfully acquired and read full text. In the default branch, ground it in the validated per-paper read and exact acquired text. In the three-Codex fallback, ground it directly in the assigned manifest's exact full-text path. Re-read close calls around the cutoff and reflect the user's priorities within the two declared score dimensions; do not add a hidden tie-break dimension.
