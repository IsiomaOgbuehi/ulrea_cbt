# Load testing the exam

Simulated candidates sit one exam on **staging** the way the exam page does:
start, load the questions, answer at a human pace, keep the page's background
requests going (autosaves, status checks), and submit.

Never point this at production: it creates attempts and signs its own tokens.

## Before you start

1. **Make staging look like production.** Same database size and region, same
   number of replicas, same Redis. A test against a smaller setup only tells
   you about that setup.
2. **Create an exam on staging** with a realistic number of questions (say
   40–60, mostly multiple choice), a duration of 30–60 minutes, and get it
   approved and live. Note its id.
3. **Seed candidates** for it (from `backend/services/cbt_service`, with
   staging's `DATABASE_URL` in the environment):

   ```sh
   uv run python -m loadtest.seed --exam-id <exam-id> --students 5000 --out students.csv --yes
   ```

   It prints the database host first: check it's staging. The candidates exist
   only as assignments on that exam; the test signs tokens for them with
   staging's JWT secret.

## Run

```sh
export LOADTEST_JWT_SECRET='<staging JWT_SECRET>'
export LOADTEST_CLIENT=current        # or: batched (the new exam page)
uv run --with locust==2.32.4 locust -f loadtest/locustfile.py \
    --host https://<staging cbt host> --users 5000 --spawn-rate 100
```

Open http://localhost:8089 for live charts, or add `--headless --run-time 20m
--csv results/run1` to save the numbers.

- `--users` is how many candidates sit the exam at once.
- `--spawn-rate` is how many start each second: the start of an exam. 100/s
  means 5,000 candidates are all in within a minute.
- `LOADTEST_ANSWER_SECONDS=20-60` is time per question; shorten it (`5-15`)
  for a harsher test.
- One laptop drives a few thousand candidates. For more, run Locust
  distributed: one `--master` and several `--worker` processes or machines.

## Sign-ins (auth service)

Signing in checks a hashed answer, which costs CPU. Test it separately with
real staging student accounts (create them with the bulk student upload) in a
CSV with columns `access_code,answer`:

```sh
LOADTEST_LOGINS=logins.csv uv run --with locust==2.32.4 locust -f loadtest/locust_login.py \
    --host https://<staging auth host> --users 2000 --spawn-rate 100
```

## What to look at

| | Good | Trouble |
| --- | --- | --- |
| Failures | 0% | any 500, or 503 / timeouts |
| p95 of "save answer(s)" and "status" | under 500 ms | rising steadily as users grow |
| "start attempt" | 429s are fine (the waiting room) | 500s |
| Database (Supabase) | CPU under ~70%, connections under the limit | CPU pinned, connections at the limit |
| cbt `/health` | `ok`, buffer backlog small | backlog growing, pool near full |

Plan: run the **current** client first (the baseline: where does today's code
break?), then deploy the changes to staging and run **batched** with the same
numbers. Then ramp up (5k → 10k → 20k) until something breaks, fix it, repeat.
Aim to survive twice your largest expected exam.

## Clean up

```sh
uv run python -m loadtest.seed --exam-id <exam-id> --cleanup --yes
```

Removes only what the seed created: those candidates' assignments, attempts,
answers and violations.

## Rate limits and the proxy secret during a run

- All simulated candidates come from one machine. Signed-in traffic (exams) is
  limited per student, so it's unaffected, but sign-ins are limited per network
  address. For the sign-in test set `RATE_LIMIT_PER_NETWORK_PER_MINUTE=0` on the
  staging auth service for the run, then put it back.
- If staging has `PROXY_SHARED_SECRET` set, export the same value as
  `LOADTEST_PROXY_SECRET` before running Locust, or every request gets 403.
- Each seeded student's answer is right, so the sign-in lockout (10 wrong
  attempts per account in 15 minutes) never triggers in a normal run.
