"""بخش‌های تازه‌ی پنل مدیریت: مدیریت ایستگاه‌ها و متن آن‌ها، کاربرگ‌ها، دسترسی دوره‌ی کامل، تنظیمات، ویرایش پیام‌ها و لحن."""
from __future__ import annotations

import logging
import re
import shutil
import time
from pathlib import Path

import yaml

from .bale import inline_keyboard
from .content import Station
from .ingest import docx_to_markdown
from .knowledge import parse_front_matter

log = logging.getLogger(__name__)
BACK = [("⬅️ پنل مدیریت", "adm:home")]
# پیام‌هایی که ادمین از داخل بازو می‌تواند ویرایش کند: (کلید، برچسب، فهرستی؟)
EDITABLE_MSGS = [
    ("welcome", "پیام خوش‌آمد", False), ("welcome_back", "پیام بازگشت", False),
    ("about", "درباره‌ی مهرمان", False), ("help", "راهنما", False),
    ("ask_prompt", "دعوت به پرسش", False), ("paid_station", "پیام ایستگاه قفل (پولی)", False),
    ("paid_granted", "پیام فعال‌شدن دوره‌ی کامل", False), ("ask_reminder", "پرسش ساعت یادآوری", False),
    ("reminder", "پیام‌های یادآوری (هر خط یک پیام)", True), ("refer_intro", "مقدمه‌ی ارتباط با مشاور", False),
    ("refer_done", "پیام پایان ارجاع", False), ("limit_reached", "پیام سقف روزانه", False),
]
ACC_LIMIT = 60000


def _clean_name(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()[:60]


class AdminExtra:
    # ───────────── مسیرها ─────────────
    def _kfile(self, order: int) -> Path:
        return self.cfg.knowledge_dir / f"station-{order:02d}.md"

    def _station_text(self, order: int) -> str:
        p = self._kfile(order)
        if not p.exists():
            return ""
        return parse_front_matter(p.read_text(encoding="utf-8"))[1].strip()

    def _write_station_text(self, st: Station, body: str) -> None:
        self.cfg.knowledge_dir.mkdir(parents=True, exist_ok=True)
        title = f"ایستگاه {st.order}: {st.name}".replace('"', "'")
        self._kfile(st.order).write_text(
            f'---\ntitle: "{title}"\naudience: internal\nstation: {st.order}\n---\n\n{body.strip()}\n', encoding="utf-8")

    def _st(self, order: int) -> Station | None:
        c = self.content.default_course
        return c.by_order(order) if c else None

    # ───────────── ایستگاه‌ها ─────────────
    def adm_stations(self, chat_id: int) -> None:
        c = self.content.default_course
        if not c:
            return self.say(chat_id, "دوره‌ای نیست.", inline_keyboard([BACK]))
        rows, row = [], []
        fm = self.free_max()
        for s in c.stations:
            has = "📘" if self._kfile(s.order).exists() else "▫️"
            lock = "🔒" if s.order > fm else ""
            row.append((f"{has}{lock} {s.order}. {s.name}", f"adm:st:{s.order}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        self.say(chat_id, "📚 ایستگاه‌ها\n📘 = متن کامل دارد • 🔒 = فقط دوره‌ی کامل (بعد از ایستگاه "
                 f"{fm})\nیک ایستگاه را برای افزودن/ویرایش متن، نام و کاربرگ‌ها انتخاب کنید:",
                 inline_keyboard(rows + [[("➕ ایستگاه جدید", "adm:stnew")], BACK]))

    def adm_station_menu(self, chat_id: int, order: int) -> None:
        st = self._st(order)
        if not st:
            return self.adm_stations(chat_id)
        body = self._station_text(order)
        wcount = len(self.content.worksheets_for(st))
        info = f"{len(body)} نویسه" if body else "هنوز متنی ندارد"
        self.say(chat_id, f"📍 ایستگاه {order}: {st.name}\n«{st.subtitle}»\nسطح دسترسی: "
                 f"{'قفل (دوره‌ی کامل)' if order > self.free_max() else 'رایگان'}\nمتن ایستگاه: {info}\nکاربرگ‌ها: {wcount}",
                 inline_keyboard([
                     [("✏️ جایگزینی متن", f"adm:stt:{order}:r"), ("➕ افزودن به متن", f"adm:stt:{order}:a")],
                     [("👁 مشاهده‌ی متن", f"adm:stv:{order}"), ("🗑 حذف متن", f"adm:std:{order}")],
                     [("🏷 تغییر نام/زیرعنوان", f"adm:stn:{order}"), ("📝 کاربرگ‌ها", f"adm:stw:{order}")],
                     [("⬅️ ایستگاه‌ها", "adm:sts")]]))

    def _acc_start(self, chat_id: int, target: str, meta: dict, prompt: str) -> None:
        self.db.set_state(chat_id, "adm_acc", {"target": target, "parts": [], **meta})
        self.say(chat_id, prompt + "\n\n(متن بلند را می‌توانید در چند پیام بفرستید، یا فایل Word بدهید. "
                 "وقتی تمام شد «✅ ذخیره» را بزنید. برای انصراف: /cancel)")

    def _acc_add(self, chat_id: int, text: str, data: dict) -> None:
        text = text.strip()
        if sum(len(p) for p in data["parts"]) + len(text) > ACC_LIMIT:
            return self.say(chat_id, "حجم متن از سقف مجاز گذشت؛ همین مقدار را ذخیره کنید و بقیه را «افزودن» کنید.",
                            inline_keyboard([[("✅ ذخیره", "adm:accsave")]]))
        data["parts"].append(text)
        self.db.set_state(chat_id, "adm_acc", data)
        n = sum(len(p) for p in data["parts"])
        self.say(chat_id, f"📥 بخش {len(data['parts'])} دریافت شد (جمعاً {n} نویسه). ادامه را بفرستید یا ذخیره کنید.",
                 inline_keyboard([[("✅ ذخیره", "adm:accsave"), ("انصراف", "adm:home")]]))

    def _acc_save(self, chat_id: int) -> None:
        state, data = self.db.state(chat_id)
        if state != "adm_acc" or not data.get("parts"):
            return self.admin_home(chat_id)
        body = "\n\n".join(data["parts"]).strip()
        self.db.set_state(chat_id)
        if data["target"] == "station":
            st = self._st(data["order"])
            if data.get("mode") == "a":
                old = self._station_text(st.order)
                body = f"{old}\n\n{body}" if old else body
            if self._kfile(st.order).exists():
                shutil.copy(self._kfile(st.order), self._kfile(st.order).with_suffix(f".md.bak-{int(time.time())}"))
            self._write_station_text(st, body)
            return self.say(chat_id, f"✅ متن ایستگاه {st.order} ({st.name}) ذخیره شد.\n" + self._reload_text(),
                            inline_keyboard([[(f"⬅️ ایستگاه {st.order}", f"adm:st:{st.order}")], BACK]))
        if data["target"] == "persona":
            p = self.cfg.content_dir / "persona.md"
            if p.exists():
                shutil.copy(p, p.with_suffix(f".md.bak-{int(time.time())}"))
            p.write_text(body + "\n", encoding="utf-8")
            return self.say(chat_id, "✅ لحن و هویت بازو به‌روز شد.\n" + self._reload_text(), inline_keyboard([BACK]))

    def admin_document(self, chat_id: int, msg: dict) -> bool:
        """فایل Word ادمین در حالت‌های جمع‌کردن متن (ایستگاه/لحن) یا کاربرگ (با کپشن /text). True = رسیدگی شد."""
        state, data = self.db.state(chat_id)
        doc, caption = msg["document"], (msg.get("caption") or "").strip()
        name = (doc.get("file_name") or "").lower()
        is_text_doc = name.endswith((".docx", ".txt", ".md"))
        if state == "adm_acc" and is_text_doc:
            self._acc_add(chat_id, self._doc_text(doc, name), data)
            return True
        if state == "adm_w_steps" and is_text_doc and caption.startswith("/text"):
            text = self._doc_text(doc, name)
            data.setdefault("raw", []).append(text)
            data["steps"] = data.get("steps", [])
            self.db.set_state(chat_id, "adm_w_steps", data)
            self._ws_progress(chat_id, data)
            return True
        return False

    def _doc_text(self, doc: dict, name: str) -> str:
        raw = self.client.download_file(doc["file_id"])
        if name.endswith(".docx"):
            return docx_to_markdown(raw).strip()
        return raw.decode("utf-8", errors="ignore").strip()

    # ───────────── کاربرگ‌ها ─────────────
    def adm_station_worksheets(self, chat_id: int, order: int) -> None:
        st = self._st(order)
        ws = self.content.worksheets_for(st) if st else []
        rows = [[(f"{'✍️' if w.questions else '📄'} {w.title[:30]}", f"adm:wsv:{w.id}")] for w in ws]
        self.say(chat_id, f"📝 کاربرگ‌های ایستگاه {order}: {st.name}\n✍️ = تمرین تعاملی آماده • 📄 = فایل/متن",
                 inline_keyboard(rows + [[("➕ کاربرگ جدید", f"adm:ws:{order}")],
                                         [(f"⬅️ ایستگاه {order}", f"adm:st:{order}")]]))

    def adm_ws_view(self, chat_id: int, wid: str) -> None:
        w = self.content.worksheets.get(wid)
        if not w:
            return self.admin_home(chat_id)
        st = self.content.station_by_id(w.station)
        qs = "\n".join(f"{i}. {q}" for i, q in enumerate(w.questions, 1)) or "(هنوز به پرسش تبدیل نشده)"
        self.say(chat_id, f"📝 {w.title}\nایستگاه: {st.name if st else w.station}\nپیوست‌ها: {len(w.attachments)}\n\nپرسش‌های تمرین:\n{qs}",
                 inline_keyboard([[("🔄 ساخت دوباره‌ی پرسش‌ها", f"adm:wsr:{wid}"), ("🗑 حذف", f"adm:wsd:{wid}")],
                                  [("⬅️ کاربرگ‌ها", f"adm:stw:{st.order if st else 1}")]]))

    def adm_ws_regen(self, chat_id: int, wid: str) -> None:
        w = self.content.worksheets.get(wid)
        if not w:
            return self.admin_home(chat_id)
        self.say(chat_id, "⏳ در حال تبدیل متن کاربرگ به پرسش‌ها…")
        w.questions = []
        ok = self.ensure_questions(w)
        self.say(chat_id, "✅ پرسش‌ها ساخته شد." if ok else "❌ تبدیل انجام نشد (متنی نیست یا مدل پاسخ نداد).")
        self.adm_ws_view(chat_id, wid)

    def adm_ws_delete(self, chat_id: int, wid: str, confirmed: bool) -> None:
        w = self.content.worksheets.get(wid)
        if not w:
            return self.admin_home(chat_id)
        if not confirmed:
            return self.say(chat_id, f"کاربرگ «{w.title}» حذف شود؟",
                            inline_keyboard([[("بله، حذف", f"adm:wsdok:{wid}"), ("انصراف", f"adm:wsv:{wid}")]]))
        if w.path and w.path.exists():
            w.path.rename(w.path.with_suffix(".yaml.deleted"))
        (self.cfg.knowledge_dir / f"ws-{wid}.md").unlink(missing_ok=True)
        self.say(chat_id, "حذف شد.\n" + self._reload_text(), inline_keyboard([BACK]))

    def save_worksheet_knowledge(self, wid: str, title: str, order: int, text: str) -> None:
        """متن کاربرگ (شامل راهنمای تفسیر) برای بازخورد و پرسش‌وپاسخ در دانش ایستگاه هم ثبت می‌شود."""
        self.cfg.knowledge_dir.mkdir(parents=True, exist_ok=True)
        t = f"کاربرگ {title}".replace('"', "'")
        (self.cfg.knowledge_dir / f"ws-{wid}.md").write_text(
            f'---\ntitle: "{t}"\naudience: internal\nstation: {order}\n---\n\n{text.strip()}\n', encoding="utf-8")

    # ───────────── دسترسی دوره‌ی کامل ─────────────
    def adm_paid_home(self, chat_id: int) -> None:
        n = len(self.db.paid_users())
        self.say(chat_id, f"💳 دسترسی دوره‌ی کامل\nبخش رایگان: ایستگاه ۱ تا {self.free_max()}\n"
                 f"دارندگان دوره‌ی کامل: {n} نفر\n\nکاربرانی که پول داده‌اند را اینجا فعال کنید تا ایستگاه "
                 f"{self.free_max() + 1} به بعد، کاربرگ‌ها و پاسخ‌گویی کامل برایشان باز شود.",
                 inline_keyboard([[("➕ فعال‌سازی کاربر", "adm:paidadd"), ("➖ لغو دسترسی", "adm:paiddel")],
                                  [("📋 فهرست دارندگان", "adm:paidlist"), ("🎚 آخرین ایستگاه رایگان", "adm:freemax")], BACK]))

    def adm_paid_list(self, chat_id: int) -> None:
        us = self.db.paid_users()
        lines = [f"💳 دارندگان دوره‌ی کامل ({len(us)})"] + [
            f"• {u['name'] or '-'} | " + (f"@{u['username']}" if u["username"] else "-") + f" | {u['chat_id']}" for u in us]
        self.say(chat_id, "\n".join(lines) if us else "هنوز کسی فعال نشده.", inline_keyboard([BACK]))

    def _paid_apply(self, chat_id: int, text: str, grant: bool) -> None:
        refs = [r for r in re.split(r"[\s,،]+", text) if r.strip()]
        done, missing = [], []
        for r in refs:
            rr = r.strip().lstrip("@")
            if rr.lstrip("-").isdigit():
                self.db.set_paid(int(rr), grant)
                done.append(int(rr))
            else:
                found, _ = self.db.find_users([rr])
                if found:
                    self.db.set_paid(found[0]["chat_id"], grant)
                    done.append(found[0]["chat_id"])
                else:
                    missing.append(r)
        self.db.set_state(chat_id)
        if grant:
            for uid in done:  # خبر به کاربر (اگر بازو را بسته باشد خطا نادیده گرفته می‌شود)
                try:
                    self.client.send_message(uid, self.m("paid_granted"))
                except Exception:
                    log.warning("paid notice failed for %s", uid)
        out = f"✅ {'فعال شد' if grant else 'لغو شد'}: {len(done)} نفر"
        if missing:
            out += f"\n⚠️ پیدا نشد (باید قبلاً بازو را استارت کرده باشند، یا شناسه‌ی عددی بدهید): {'، '.join(missing)}"
        self.say(chat_id, out, inline_keyboard([[("💳 دسترسی‌ها", "adm:paid")], BACK]))

    # ───────────── تنظیمات ─────────────
    def adm_settings(self, chat_id: int) -> None:
        on = lambda k: "روشن ✅" if self.db.get_setting(k, True) else "خاموش ⛔"
        self.say(chat_id, "⚙️ تنظیمات\n"
                 f"• پرسش روزانه‌ی ارزیابی: {on('daily_question')}\n• ارسال خودکار کاربرگ روزانه: {on('daily_worksheet')}\n"
                 f"• سقف پرسش روزانه‌ی هر کاربر: {self.q_limit()}\n• ساعت‌های پیشنهادی یادآوری: {'، '.join(self.reminder_options())}\n"
                 f"• آخرین ایستگاه رایگان: {self.free_max()}",
                 inline_keyboard([[("🔁 پرسش روزانه", "adm:tg:daily_question"), ("🔁 کاربرگ روزانه", "adm:tg:daily_worksheet")],
                                  [("⏰ ساعت‌های یادآوری", "adm:ro"), ("🔢 سقف پرسش روزانه", "adm:lim")],
                                  [("🎚 آخرین ایستگاه رایگان", "adm:freemax")], BACK]))

    def adm_reminder_opts(self, chat_id: int) -> None:
        opts = self.reminder_options()
        rows = [[(f"➖ {t}", f"adm:rod:{i}")] for i, t in enumerate(opts)]
        self.say(chat_id, "⏰ ساعت‌هایی که کاربر هنگام تنظیم یادآوری می‌بیند. برای حذف روی ساعت بزنید یا یکی اضافه کنید.",
                 inline_keyboard(rows + [[("➕ افزودن ساعت", "adm:roa")], [("⬅️ تنظیمات", "adm:set")]]))

    # ───────────── ویرایش پیام‌ها و لحن ─────────────
    def adm_msgs(self, chat_id: int) -> None:
        rows = [[(label, f"adm:me:{i}")] for i, (_, label, _) in enumerate(EDITABLE_MSGS)]
        self.say(chat_id, "✏️ کدام پیام را ویرایش کنیم؟", inline_keyboard(rows + [BACK]))

    def adm_msg_edit(self, chat_id: int, idx: int) -> None:
        key, label, is_list = EDITABLE_MSGS[idx]
        cur = self.content.messages.get(key, "")
        cur = "\n".join(cur) if isinstance(cur, list) else str(cur)
        self.db.set_state(chat_id, "adm_msg", {"idx": idx})
        self.say(chat_id, f"✏️ {label}\n\nمتن فعلی:\n{cur[:2500]}")
        self.say(chat_id, "متن جدید را بفرستید" + (" (هر خط یک پیام؛ می‌توانید {name} و {station} بگذارید)." if is_list else
                 " (جاگذاری‌های موجود مثل {name} و {station} را نگه دارید)."),
                 inline_keyboard([[("↩️ بازگشت به متن پیش‌فرض", f"adm:mr:{idx}"), ("انصراف", "adm:msgs")]]))

    def adm_persona(self, chat_id: int) -> None:
        n = len(self.content.persona)
        self.say(chat_id, f"🎭 لحن و هویت بازو ({n} نویسه). این متن تعیین می‌کند بازو چطور حرف بزند.",
                 inline_keyboard([[("📥 دریافت متن فعلی", "adm:perget"), ("✏️ جایگزینی کامل", "adm:perset")], BACK]))

    # ───────────── توزیع کال‌بک‌ها ─────────────
    def admin_callback_ext(self, chat_id: int, act: str, rest: str) -> bool:
        a = rest.split(":")
        if act == "sts":
            self.adm_stations(chat_id)
        elif act == "st":
            self.adm_station_menu(chat_id, int(a[0]))
        elif act == "stt":
            st = self._st(int(a[0]))
            self._acc_start(chat_id, "station", {"order": st.order, "mode": a[1]},
                            f"متن کامل ایستگاه {st.order} ({st.name}) را بفرستید. "
                            + ("متن فعلی کاملاً جایگزین می‌شود." if a[1] == "r" else "به انتهای متن فعلی اضافه می‌شود."))
        elif act == "stv":
            body = self._station_text(int(a[0]))
            self.say(chat_id, body[:12000] if body else "هنوز متنی نیست.",
                     inline_keyboard([[(f"⬅️ ایستگاه {a[0]}", f"adm:st:{a[0]}")]]))
        elif act == "std":
            self.say(chat_id, "متن این ایستگاه حذف شود؟ (یک نسخه‌ی پشتیبان در پوشه‌ی دانش می‌ماند)",
                     inline_keyboard([[("بله، حذف", f"adm:stdok:{a[0]}"), ("انصراف", f"adm:st:{a[0]}")]]))
        elif act == "stdok":
            p = self._kfile(int(a[0]))
            if p.exists():
                p.rename(p.with_suffix(f".md.bak-{int(time.time())}"))
            self.say(chat_id, "حذف شد.\n" + self._reload_text(), inline_keyboard([[(f"⬅️ ایستگاه {a[0]}", f"adm:st:{a[0]}")]]))
        elif act == "stn":
            self.db.set_state(chat_id, "adm_stname", {"order": int(a[0])})
            self.say(chat_id, "نام جدید و زیرعنوان را به‌صورت «نام | زیرعنوان» بفرستید (زیرعنوان اختیاری).")
        elif act == "stnew":
            self.db.set_state(chat_id, "adm_stnew")
            self.say(chat_id, "ایستگاه جدید: «نام | زیرعنوان» را بفرستید؛ مثلاً: پل آشتی | از دعوا تا راه‌حل")
        elif act == "stw":
            self.adm_station_worksheets(chat_id, int(a[0]))
        elif act == "wsv":
            self.adm_ws_view(chat_id, rest)
        elif act == "wsr":
            self.adm_ws_regen(chat_id, rest)
        elif act == "wsd":
            self.adm_ws_delete(chat_id, rest, False)
        elif act == "wsdok":
            self.adm_ws_delete(chat_id, rest, True)
        elif act == "accsave":
            self._acc_save(chat_id)
        elif act == "paid":
            self.adm_paid_home(chat_id)
        elif act == "paidlist":
            self.adm_paid_list(chat_id)
        elif act == "paidadd":
            self.db.set_state(chat_id, "adm_paid_add")
            self.say(chat_id, "شناسه‌ی عددی یا @نام‌کاربری کاربران را بفرستید (هر کدام در یک خط یا با کاما). "
                     "دسترسی کامل فعال و به خود کاربر خبر داده می‌شود.")
        elif act == "paiddel":
            self.db.set_state(chat_id, "adm_paid_del")
            self.say(chat_id, "شناسه یا @نام‌کاربری کسانی که دسترسی‌شان لغو شود را بفرستید.")
        elif act == "freemax":
            self.db.set_state(chat_id, "adm_freemax")
            self.say(chat_id, f"ایستگاه‌های ۱ تا چند رایگان باشند؟ (فعلاً {self.free_max()}) یک عدد بفرستید.")
        elif act == "set":
            self.adm_settings(chat_id)
        elif act == "tg":
            self.db.set_setting(rest, not self.db.get_setting(rest, True))
            self.adm_settings(chat_id)
        elif act == "ro":
            self.adm_reminder_opts(chat_id)
        elif act == "rod":
            opts = self.reminder_options()
            if 0 <= int(a[0]) < len(opts) and len(opts) > 1:
                opts.pop(int(a[0]))
                self.db.set_setting("reminder_options", opts)
            self.adm_reminder_opts(chat_id)
        elif act == "roa":
            self.db.set_state(chat_id, "adm_roa")
            self.say(chat_id, "ساعت جدید را به شکل ۲۰:۳۰ بفرستید.")
        elif act == "lim":
            self.db.set_state(chat_id, "adm_lim")
            self.say(chat_id, f"سقف پرسش روزانه‌ی هر کاربر؟ (فعلاً {self.q_limit()}) یک عدد بفرستید.")
        elif act == "msgs":
            self.adm_msgs(chat_id)
        elif act == "me":
            self.adm_msg_edit(chat_id, int(a[0]))
        elif act == "mr":
            self.content.clear_override(EDITABLE_MSGS[int(a[0])][0])
            self.say(chat_id, "✅ به متن پیش‌فرض برگشت.", inline_keyboard([[("✏️ پیام‌ها", "adm:msgs")], BACK]))
        elif act == "per":
            self.adm_persona(chat_id)
        elif act == "perget":
            self.say(chat_id, self.content.persona or "(خالی)")
        elif act == "perset":
            self._acc_start(chat_id, "persona", {}, "متن کامل جدید «لحن و هویت» را بفرستید (جایگزین متن فعلی می‌شود؛ نسخه‌ی قبلی پشتیبان گرفته می‌شود).")
        else:
            return False
        return True

    def admin_state_text_ext(self, chat_id: int, text: str, state: str, data: dict) -> bool:
        if state == "adm_acc":
            self._acc_add(chat_id, text, data)
            return True
        if state in ("adm_stname", "adm_stnew"):
            name, _, sub = text.partition("|")
            name, sub = _clean_name(name), _clean_name(sub)
            if not name:
                self.say(chat_id, "نام را بنویسید.")
                return True
            c = self.content.default_course
            self.db.set_state(chat_id)
            if state == "adm_stname":
                st = c.by_order(data["order"])
                st.name = name
                if sub:
                    st.subtitle = sub
            else:
                order = max((s.order for s in c.stations), default=0) + 1
                st = Station(id=f"s{order:02d}", order=order, name=name, subtitle=sub,
                             level="مقدماتی" if order <= self.free_max() else "پیشرفته")
                c.stations.append(st)
            self.content.save_course(c)
            self.content.reload()
            self.say(chat_id, f"✅ ایستگاه {st.order}: {name} ذخیره شد.")
            self.adm_station_menu(chat_id, st.order)
            return True
        if state in ("adm_paid_add", "adm_paid_del"):
            self._paid_apply(chat_id, text, state == "adm_paid_add")
            return True
        if state in ("adm_freemax", "adm_lim"):
            from .textutil import normalize
            t = normalize(text).strip()
            if not t.isdigit() or not (1 <= int(t) <= 500):
                self.say(chat_id, "یک عدد معتبر بفرستید.")
                return True
            self.db.set_state(chat_id)
            self.db.set_setting("free_max_station" if state == "adm_freemax" else "daily_limit", int(t))
            self.say(chat_id, "✅ ذخیره شد.")
            self.adm_settings(chat_id)
            return True
        if state == "adm_roa":
            from .textutil import normalize
            t = normalize(text).replace("٫", ":").strip()
            m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", t)
            if not m:
                self.say(chat_id, "ساعت را به شکل ۲۰:۳۰ بفرستید.")
                return True
            opts = self.reminder_options()
            hhmm = f"{int(m.group(1)):02d}:{m.group(2)}"
            if hhmm not in opts:
                opts.append(hhmm)
                opts.sort()
            self.db.set_state(chat_id)
            self.db.set_setting("reminder_options", opts)
            self.adm_reminder_opts(chat_id)
            return True
        if state == "adm_msg":
            key, label, is_list = EDITABLE_MSGS[data["idx"]]
            value = [l.strip() for l in text.splitlines() if l.strip()] if is_list else text.strip()
            self.content.save_override(key, value)
            self.db.set_state(chat_id)
            self.say(chat_id, f"✅ «{label}» به‌روز شد.", inline_keyboard([[("✏️ پیام‌ها", "adm:msgs")], BACK]))
            return True
        return False
