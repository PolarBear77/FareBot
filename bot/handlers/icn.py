"""Admin /icn: the destination list of the Incheon alert (tools/icn_deals.py), kept in services/destinations.

    /icn                 list
    /icn add DAD FUK     add, each code checked now rather than at search time
    /icn remove ROM      remove
"""
from html import escape

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

from bot.auth import admin_id
from services import destinations

USAGE = ("사용법: <code>/icn</code> 목록 · <code>/icn add DAD</code> 추가 · <code>/icn remove ROM</code> 삭제\n"
         "공항 코드(ICN, NRT)와 도시 코드(TYO, OSA, PAR, ROM) 모두 됩니다.")
ADMIN_ONLY = "인천 알림 목적지는 봇 관리자만 바꿀 수 있습니다."


def list_text() -> str:
    codes = destinations.load()
    lines = [f"✈️ <b>인천 알림 목적지</b> ({len(codes)}곳)"]
    lines += [f"• <code>{code}</code> {escape(destinations.describe(code) or '')}" for code in codes]
    return "\n".join(lines + ["", USAGE])


def change(action: str, codes: list[str]) -> str:
    lines = []
    for raw in codes:
        if action == "add":
            try:
                code, added = destinations.add(raw)
            except destinations.InvalidCode as e:
                lines.append(f"⛔ {escape(str(e))}: 추가하지 않았습니다")
                continue
            lines.append(f"✅ <code>{code}</code> 추가" if added else f"ℹ️ <code>{code}</code>는 이미 목록에 있습니다")
        else:
            code, removed = destinations.remove(raw)
            lines.append(f"🗑️ <code>{escape(code)}</code> 삭제" if removed
                         else f"ℹ️ <code>{escape(code)}</code>는 목록에 없습니다")
    return "\n".join(lines + [f"지금 목록: {', '.join(destinations.load()) or '(비어 있음)'}"])


async def icn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != admin_id():
        await update.message.reply_text(ADMIN_ONLY)
        return
    args = context.args or []
    if not args or args[0].lower() == "list":
        await update.message.reply_text(list_text())
    elif args[0].lower() in ("add", "remove") and len(args) > 1:
        await update.message.reply_text(change(args[0].lower(), args[1:]))
    else:
        await update.message.reply_text(USAGE)


icn_handler = CommandHandler("icn", icn_command)
