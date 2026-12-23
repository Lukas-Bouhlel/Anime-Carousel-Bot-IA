# Project Rules — anime_carousel_bot

## Code & Architecture Conventions
1. **Async first**: all Telegram handlers, jobs, and I/O orchestration use `async/await` (`python-telegram-bot` v21+).
2. **Strict typing**: annotate every function, method, and dataclass (`mypy`-friendly, `from __future__ import annotations`).
3. **Layering (MVC / Layers)**:
   - `models/`: pure dataclasses & enums, zero Telegram/SQLite imports.
   - `repositories/`: parameterized SQLite queries only, no business rules.
   - `services/`: business logic, circular navigation, filtering, voting, validation.
   - `ui/`: `InlineKeyboardMarkup` builders and `callback_data` codecs.
   - `handlers/`: thin Telegram controllers delegating to services.
   - `jobs/`: `JobQueue` scheduled publishing and carousel refresh.
4. **Telegram callback invariants**:
   - Every `callback_data` string MUST be `<= 64` bytes (UTF-8 encoded). Assert or validate in builders/tests.
   - Always call `await query.answer()` on every callback query path (including errors and no-ops).
   - Handle `telegram.error.BadRequest` containing `"Message is not modified"` gracefully (no crash, silent no-op after `query.answer()`).
5. **Security & Configuration**:
   - Never hardcode `ADMIN_IDS`, `BOT_TOKEN`, or channel IDs in source code. Load them from environment variables via `config/settings.py`.
   - Escape user-supplied text with `html.escape` when sending HTML parse mode messages.
   - Always use parameterized SQL queries (`?` placeholders).

## Testing Rules (Targeted Execution)
- Tests are organized by domain:
  - `tests/unit/test_repository.py`
  - `tests/unit/test_carousel_service.py`
  - `tests/unit/test_keyboards.py`
  - `tests/unit/test_scheduler.py`
- After a change, **run only the unit tests impacted by the modified modules** (e.g. `pytest tests/unit/test_carousel_service.py -q`).
- Run the full test suite only before a final commit or after a cross-cutting change (`models/` or `repositories/`).
- Do not re-run a test file that already passed if neither its scope nor its direct dependencies changed.

## TikTok Publishing Rules
- Photo Carousel API accepts **JPEG/WebP only** (no PNG).
- Caption length MUST NEVER exceed **4000 characters** (prompt targets `<= 2200`, code clamps at `3800`/`4000`).
- **5 hashtags max**, optimisés pour l'algorithme TikTok FR (3 hashtags niche `#anime #animefr #sortiesanime/#actuanime/#manga` + 2 animes les plus populaires du carrousel).
