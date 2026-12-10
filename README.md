# Hotel Manager Bot

Python program that runs a 20-room hotel through the hotel API.
It polls events, keeps local state, and acts on arrivals, cleaning,
repairs, messages and notices.

## Run

```bash
pip install requests
export HOTEL_API_KEY="your key"
python3 hotel_manager.py
```

Options: `--resume` (keep old state), `--state-file`, `--base-url`.
The key is read from `HOTEL_API_KEY` or asked at start. Never commit it.

## How it works

Each cycle:

1. Check `/status`. Stop when the day is over.
2. Read `/events` with a cursor. Skip duplicate event ids.
3. Refresh `/rooms` and the paged `/bookings` report.
4. Assign rooms to arrived guests.
5. Reply to messages. Queue repairs for room problems.
6. Handle notices.
7. Send cleaners and the repair person.
8. Save state to JSON.

## Main rules

- **Rooms:** free, clean, no cleaner inside, big enough, not held.
  Pick the smallest fitting room. Floor 1 is kept for step-free guests.
- **Comments:** learn needs from text. Step-free, max floor, min floor,
  extra guest, bigger bed, quiet.
- **Cleaning:** two cleaners. Notice rooms first, then rooms waiting
  guests need, then oldest dirty room.
- **Messages:** keyword topics. Escalate only for refund or safety.
  Never promise money.
- **Notices:** read room numbers or floors, find deadline, block rooms,
  move guests out.
- **Reliability:** 4.5 requests per second. Retry GETs. Retry POSTs only
  on 429, to avoid double actions.

## Final run: what went wrong

Score 42/100. The earlier code had these faults:

- The notice named a floor, not rooms. The code only read room numbers,
  so it ignored the notice.
- Comment wording was missed: "crutches", "top half of the building",
  "my partner got the days off".
- The API returned many 503 and 504 errors. Reads were retried, but
  some replies and assignments were late.

## Fixed after the final run

The code in this repo includes these fixes. The final run used the
earlier version.

- Floor notices block those floors for the day and move guests out.
- More comment phrases for step-free, floor limits and extra guests.

## Known limits

- Keyword matching can miss new wording. An AI model reading comments
  and notices would be more robust.
- No recheck after assignment. A blocked or unsuitable room is not
  corrected once assigned.
