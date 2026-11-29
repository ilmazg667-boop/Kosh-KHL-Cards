## 2026-11-29 — Admin contests

- Added an admin contest workflow with title, description, prize, Moscow-time deadline, and configurable 1–10 prize places.
- New contests are announced to registered, non-banned players; players join by sending «Участвую», with duplicate-entry protection.
- Expired contests are automatically closed by the worker, winners are selected randomly without duplicates, and participants/admins are notified.
- Added contest history with details including participant count, creation date, creator, deadline, prize, and winning places. Prize delivery is coordinated manually by admins.

## 2026-11-29 — Admin broadcast

- Added a 📢 Рассылка action to the admin panel.
- Admins can prepare a text or media message, review the recipient count, and explicitly confirm or cancel before sending.
- Broadcasts are sent to registered, non-banned players with throttling; delivery failures are counted and the result is written to the admin audit log.

## 2026-11-29 — Daily reward variety

- Reworked the daily reward into four randomly selected bundles: Full Wallet (1,200–2,200 coins and 1–2 crystals), Crystal Reserve (500–1,000 coins and 4–7 crystals), Daily Contract (2,200–3,400 coins), and Daily Jackpot (3,000–5,000 coins and 5–10 crystals).
- Set bundle odds to 42%, 28%, 22%, and 8%, respectively; the jackpot now has a distinct celebration message.
- Updated the daily reward notification to show the bundle name and exact rewards. The once-per-day claim restriction remains in place.

## 2026-11-29 — Public leaderboards

- Added a dedicated 🏆 Топы section to the main menu with separate top-15 lists for clans, coins, crystals, and player rating.
- Clan rankings sort by clan battle points and then clan rating; player currency rankings exclude banned accounts.
- Each leaderboard can be opened from the category menu and returns to the leaderboard selector.

# Development progress

## 2026-11-21 — Auction escrow correctness

- Fixed repeat bidding by the current leader: the wallet-availability check includes the leader's previous escrow that is refunded in the same transaction.
- Bid replacement now locks/reloads the auction row and affected wallet rows in stable ID order; the previous bidder's escrow is refunded before the new bid is debited. Settlement also refreshes locked rows after waiting for a concurrent transaction.
- Added ledger entries for bid escrow, outbid refunds, seller payout, and the 10% fee.
- Settlement reloads and locks the authoritative auction row, rechecks status/expiry, verifies that the auction card remains locked and owned by the seller, and only then transfers/pays. Reserve failure or an invalid lot refunds escrow.
- Added 5 SQLite integration tests for repeat bids, outbid refunds, preventing use of another player's escrow, reserve refunds, and idempotent settlement.

### Validation in this environment

- `python -m compileall -q app tests`: passed.
- Existing game-logic unittest suite: 6 passed.
- Auction integration tests: 5 skipped because `aiosqlite` is not installed. Installing it was attempted, but package-index network access is unavailable in this environment.
- Bot/worker startup and Docker integration were not run: project runtime dependencies (`aiogram`, `redis`, `aiosqlite`, `asyncpg`) are not all installed and no Telegram token/database services are configured.

### Next

Run the auction integration suite in a project environment after `pip install -r requirements.txt`, then add concurrency tests using PostgreSQL for simultaneous bids/settlement.

## 2026-11-29 — Daily reward message formatting

- Fixed escaped newline sequences in the daily reward notification so Telegram displays proper line breaks between the reward title, currency amounts, jackpot message, and closing text.
