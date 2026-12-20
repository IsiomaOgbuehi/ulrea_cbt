"""
Live exams on Redis: what keeps tens of thousands of candidates off the database.

- Answers are buffered in Redis as they arrive and written to Postgres in bulk
  every couple of seconds (buffer.py). Submitting writes an attempt's buffered
  answers first, so marking sees everything.
- The status poll and the save path read a small cached copy of each attempt
  (deadline, status, violations) and of each exam's questions (cache.py).
- Any change committed to an attempt, an exam or a violation clears the cached
  copies automatically (invalidation.py), so nothing has to remember to.

Every step falls back to the database when Redis fails or LIVE_EXAM_REDIS is
off: the exam keeps working, only slower.
"""
