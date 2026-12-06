"""امکانات تازه: سطح دسترسی (رایگان/پولی)، پرسش روزانه، تمرین تعاملی (کاربرگ ← پرسش ← بازخورد)."""
from __future__ import annotations

import json
import logging
import re
import threading

import yaml

from .bale import inline_keyboard
from .content import Station, Worksheet
from .llm import LLMError, Msg
from .persona import build_system_prompt, build_user_prompt, course_outline

log = logging.getLogger(__name__)
REFER_MARK = "[[REFER]]"
DEFAULT_REMINDER_TIMES = ["08:00", "18:00", "20:30", "22:00"]

DAILY_FALLBACK = ("امروز موقعیتی پیش آمد که می‌شد از مهارت‌های ایستگاه «{station}» استفاده کنید؟ "
                  "کوتاه بنویسید چه شد و شما دقیقاً چه گفتید یا چه کار کردید.")


class CourseMixin:
    # ───────────── دسترسی ─────────────
    def free_max(self) -> int:
        try:
            return int(self.db.get_setting("free_max_station", self.cfg.free_max_station))
        except (TypeError, ValueError):
            return self.cfg.free_max_station

    def is_paid(self, user) -> bool:
        return bool(user["paid"]) or self.is_admin(user["chat_id"])

    def max_station(self, user) -> int:
        return 999 if self.is_paid(user) else self.free_max()

    def locked(self, user, order: int) -> bool:
        return order > self.max_station(user)

    def q_limit(self) -> int:
        try:
            return int(self.db.get_setting("daily_limit", self.cfg.daily_question_limit))
        except (TypeError, ValueError):
            return self.cfg.daily_question_limit

    def say_locked(self, chat_id: int) -> None:
        self.say(chat_id, self.m("paid_station"), inline_keyboard([[("🔄 تغییر ایستگاه", "st:0")]]))

    def reminder_options(self) -> list[str]:
        opts = self.db.get_setting("reminder_options", None)
        return list(opts) if opts else list(DEFAULT_REMINDER_TIMES)

    def sys_prompt(self, user, st: Station | None) -> str:
        c = self._course(user)
        outline = course_outline(c.stations, self.free_max(), self.is_paid(user)) if c else ""
        return build_system_prompt(self.content.persona, st, user["name"], outline, self.is_paid(user))

    # ───────────── کمک‌های مدل ─────────────
    @staticmethod
    def extract_json(text: str):
        text = text.strip()
        m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
        if m:
            text = m.group(1).strip()
        for opener, closer in (("{", "}"), ("[", "]")):
            i, j = text.find(opener), text.rfind(closer)
            if i != -1 and j > i:
                try:
                    return json.loads(text[i:j + 1])
                except ValueError:
                    continue
        return None

    def ensure_questions(self, ws: Worksheet) -> bool:
        """متن کاربرگ را با مدل به پرسش‌های تمرین تعاملی تبدیل می‌کند و در فایل کاربرگ ذخیره می‌کند."""
        if ws.questions:
            return True
        src = ws.source_text or "\n".join(ws.steps)
        if not src.strip() or ws.path is None:
            return False
        system = ("تو ابزار تبدیل «متن کاربرگ» به «پرسش‌های تمرین» هستی. فقط یک JSON معتبر برگردان، بدون هیچ توضیح اضافه. "
                  'قالب: {"purpose": "یک جمله هدف تمرین", "questions": ["...", "..."]}. '
                  "قواعد: هر پرسش مستقل، کوتاه و به فارسی ساده باشد و بتوان با یک پیام کوتاه پاسخ داد؛ "
                  "واژه‌های کاربرگ را تا جای ممکن حفظ کن؛ خانه‌های نام و تاریخ و امضا را نیاور؛ "
                  "اگر پرسشی مقیاس نمره دارد، مقیاس را داخل خود پرسش بنویس؛ حداکثر ۲۰ پرسش؛ چیزی از خودت اضافه نکن.")
        try:
            out = self.llm.generate(system, [Msg("user", f"متن کاربرگ «{ws.title}»:\n\n{src[:12000]}")], 3500)
        except LLMError as e:
            log.warning("worksheet conversion failed: %s", e)
            return False
        data = self.extract_json(out)
        qs = [str(q).strip() for q in (data or {}).get("questions", []) if str(q).strip()] if isinstance(data, dict) else []
        if not qs:
            return False
        doc = yaml.safe_load(ws.path.read_text(encoding="utf-8")) or {}
        doc["questions"] = qs[:20]
        if data.get("purpose") and not doc.get("purpose"):
            doc["purpose"] = str(data["purpose"])
        ws.path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        ws.questions, ws.purpose = doc["questions"], doc.get("purpose", ws.purpose)
        return True

    def ensure_questions_async(self) -> None:
        todo = [w for w in self.content.worksheets.values() if not w.questions and (w.source_text or w.steps)]
        if not todo:
            return

        def run():
            for w in todo:
                try:
                    self.ensure_questions(w)
                except Exception:
                    log.exception("question prep failed for %s", w.id)

        threading.Thread(target=run, daemon=True, name="wsprep").start()

    # ───────────── پرسش روزانه ─────────────
    def daily_question(self, user, st: Station) -> str:
        day = self.today()
        cache = self.__dict__.setdefault("_dq_cache", {})
        key = (st.id, day, self.is_paid(user))
        if key in cache:
            return cache[key]
        hits = self.kb.search(f"{st.name} {st.subtitle} تمرین", k=4, boost_terms=st.keywords,
                              max_station=self.max_station(user), prefer_station=st.order)
        prompt = build_user_prompt(
            f"برای مخاطبی که اکنون در ایستگاه «{st.name}» است، یک پرسش مرور روزانه‌ی کوتاه بنویس (حداکثر سه جمله). "
            "پرسش باید از او بخواهد موقعیتی از همین امروز را بگوید که می‌توانست مهارت‌های این ایستگاه را به کار ببرد، "
            "و دقیقاً بنویسد چه گفت یا چه کرد. فقط خودِ پرسش را بنویس، بدون مقدمه و بدون [[REFER]].", hits)
        try:
            out = self.llm.generate(self.sys_prompt(user, st), [Msg("user", prompt)], 400)
            q = out.replace(REFER_MARK, "").strip()
        except LLMError as e:
            log.warning("daily question failed: %s", e)
            q = ""
        q = q or DAILY_FALLBACK.format(station=st.name)
        cache[key] = q
        return q

    def cmd_daily(self, chat_id: int) -> None:
        u = self.db.user(chat_id)
        st = self._station(u)
        if not st:
            return self.say(chat_id, self.m("no_course"), self._menu())
        if self.locked(u, st.order):
            return self.say_locked(chat_id)
        q = self.daily_question(u, st)
        self.db.set_state(chat_id, "daily", {"q": q, "st": st.id})
        self.say(chat_id, f"🌿 پرسش امروز (ایستگاه «{st.name}»)\n\n{q}\n\n"
                 "پاسختان را همین‌جا بنویسید؛ بعد با هم مرورش می‌کنیم.",
                 inline_keyboard([[("⏭ امروز نه", "dailyskip:1")]]))

    def daily_answer(self, chat_id: int, text: str, data: dict) -> None:
        u = self.db.user(chat_id)
        st = self._station(u)
        self.db.set_state(chat_id)
        n = self.db.bump_usage(chat_id, self.today())
        if n > self.q_limit():
            return self.say(chat_id, self.m("limit_reached"), self._menu())
        hits = self.kb.search(f"{st.name} {st.subtitle} {text}", k=5, boost_terms=st.keywords,
                              max_station=self.max_station(u), prefer_station=st.order) if st else []
        prompt = build_user_prompt(
            "کاربر به پرسش مرور روزانه پاسخ داده است. بازخورد بده: ۱) از نکته‌ی مشخصی در گفته‌ی او قدردانی کن؛ "
            "۲) رفتار و واکنش او را با مهارت‌های همین ایستگاه تطبیق بده (بدون سرزنش)؛ "
            "۳) اگر جای بهتری برای واکنش بود، یک جمله‌ی نمونه‌ی عملی پیشنهاد کن؛ ۴) با یک پرسش ملایم یا یک قدم کوچک برای فردا تمام کن. "
            f"حدود ۶ تا ۹ جمله.\n\nپرسش روزانه: {data.get('q', '')}\nپاسخ کاربر: {text}", hits)
        self.client.typing(chat_id)
        try:
            out = self.llm.generate(self.sys_prompt(u, st), self._history_msgs(chat_id) + [Msg("user", prompt)], 1200)
        except LLMError as e:
            log.warning("LLM failed (daily): %s", e)
            return self.say(chat_id, self.m("llm_error"), self._menu())
        need_refer = REFER_MARK in out
        out = out.replace(REFER_MARK, "").strip() or self.m("error")
        self.db.add_history(chat_id, "user", f"[پرسش روزانه] {data.get('q', '')}\n{text}")
        self.db.add_history(chat_id, "assistant", out)
        if st:
            self.db.mark_done(chat_id, st.id, f"daily-{self.today()}", "done")
        rows = [[("🗣 پرسش دیگری دارم", "askmore:1"), ("📝 تمرین امروز", "practice:1")]]
        if need_refer:
            rows.insert(0, [("🤝 ارتباط با مشاور", "refer:start")])
        self.say(chat_id, out, inline_keyboard(rows))

    def _history_msgs(self, chat_id: int, n: int = 6) -> list[Msg]:
        return [Msg(r, c) for r, c in self.db.history(chat_id, n)]

    # ───────────── تمرین تعاملی ─────────────
    def ws_start(self, chat_id: int, wid: str, fresh: bool = False) -> None:
        ws = self.content.worksheets.get(wid)
        u = self.db.user(chat_id)
        if not ws:
            return self.say(chat_id, self.m("error"), self._menu())
        st = self.content.station_by_id(ws.station)
        if st and self.locked(u, st.order):
            return self.say_locked(chat_id)
        if not ws.questions:
            self.client.typing(chat_id)
            if not self.ensure_questions(ws):
                return self.say(chat_id, self.m("ws_not_ready"), self._menu())
        if fresh:
            self.db.clear_partial(chat_id, wid)
        answers = self.db.get_partial(chat_id, wid)[: len(ws.questions)]
        n = len(ws.questions)
        if len(answers) >= n:  # همه‌ی پرسش‌ها جواب داده شده ولی جمع‌بندی انجام نشده
            self.db.set_state(chat_id)
            return self._ws_feedback(chat_id, ws, answers)
        self.db.set_state(chat_id, "ws_run", {"id": wid, "i": len(answers), "a": answers, "phase": "ask"})
        if answers:
            self.say(chat_id, f"✍️ {ws.title}\nپاسخ‌های قبلی‌تان ({len(answers)} از {n}) محفوظ است؛ از پرسش {len(answers) + 1} ادامه می‌دهیم 🌿",
                     inline_keyboard([[("🔄 شروع از اول", f"wsfresh:{wid}")]]))
        else:
            self.say(chat_id, f"✍️ {ws.title}\n{n} پرسش دارد؛ هر کدام را که آماده شدید بنویسید. "
                     "بعد از هر پاسخ بازخورد کوتاهی می‌دهم، و اگر درباره‌ی پرسش‌ها سؤالی داشتید همان‌جا بپرسید.")
        self._ws_ask(chat_id, ws, len(answers))

    def _ws_ask(self, chat_id: int, ws: Worksheet, i: int) -> None:
        self.say(chat_id, f"({i + 1}/{len(ws.questions)}) {ws.questions[i]}",
                 inline_keyboard([[("⏭ رد کردن", "wsskip:1"), ("⏸ ادامه بعداً", "wsquit:1")]]))

    def ws_answer(self, chat_id: int, text: str, data: dict) -> None:
        ws = self.content.worksheets.get(data.get("id", ""))
        if not ws:
            self.db.set_state(chat_id)
            return self.say(chat_id, self.m("error"), self._menu())
        text = text.strip()
        i = len(data["a"]) - (1 if data.get("phase") == "chat" else 0)  # پرسش جاری
        if data.get("phase") == "chat":
            return self._ws_chat(chat_id, ws, i, text, data)
        kind, reply, refer = self._ws_turn(chat_id, ws, i, text, data["a"])
        refer_kb = [[("🤝 ارتباط با مشاور", "refer:start")]] if refer else []
        if kind == "q":  # سؤال درباره‌ی کاربرگ: فقط پاسخ بده؛ پرسش بعدی را نفرست و پرسش فعلی را هم تحمیل نکن
            return self.say(chat_id, reply, inline_keyboard(refer_kb + [[("📌 نمایش دوباره‌ی پرسش", "wsagain:1"), ("⏭ رد کردن", "wsskip:1")]]))
        data["a"].append(text)
        self.db.set_partial(chat_id, ws.id, data["a"])
        if not reply:  # پاسخ عددی یا خطای مدل: بی‌صدا جلو برو
            return self._ws_next(chat_id, ws, data)
        data["phase"], data["chat"] = "chat", []
        self.db.set_state(chat_id, "ws_run", data)
        self.say(chat_id, reply, inline_keyboard(refer_kb + [[self._ws_next_button(ws, i)], [("⏸ ادامه بعداً", "wsquit:1")]]))

    def _ws_next_button(self, ws: Worksheet, i: int):
        return ("✅ پایان و جمع‌بندی", "wsnext:1") if i + 1 >= len(ws.questions) else (f"➡️ پرسش بعدی ({i + 2}/{len(ws.questions)})", "wsnext:1")

    def ws_next(self, chat_id: int) -> None:
        state, data = self.db.state(chat_id)
        ws = self.content.worksheets.get(data.get("id", "")) if state == "ws_run" else None
        if not ws:
            return
        data["phase"] = "ask"
        data.pop("chat", None)
        self._ws_next(chat_id, ws, data)

    def ws_again(self, chat_id: int) -> None:
        state, data = self.db.state(chat_id)
        ws = self.content.worksheets.get(data.get("id", "")) if state == "ws_run" else None
        if ws and len(data["a"]) < len(ws.questions):
            self._ws_ask(chat_id, ws, len(data["a"]))

    NEXT_WORDS = {"بعدی", "ادامه", "برو بعدی", "سوال بعدی", "پرسش بعدی", "بریم بعدی", "next"}

    def _ws_chat(self, chat_id: int, ws: Worksheet, i: int, text: str, data: dict) -> None:
        """گفتگوی آزاد درباره‌ی همین پرسش، تا وقتی کاربر خودش «پرسش بعدی» را بزند."""
        from .textutil import normalize
        if normalize(text).strip(" .!؟?") in {normalize(w) for w in self.NEXT_WORDS}:
            return self.ws_next(chat_id)
        u = self.db.user(chat_id)
        st = self.content.station_by_id(ws.station) or self._station(u)
        hits = self.kb.search(f"{ws.questions[i]} {text}", k=3, boost_terms=(st.keywords if st else []),
                              max_station=self.max_station(u), prefer_station=(st.order if st else None))
        chat = data.setdefault("chat", [])
        convo = "\n".join(f"کاربر: {c['u']}\nدستیار: {c['a']}" for c in chat[-3:])
        prompt = build_user_prompt(
            "کاربر هم‌اکنون در حال گفتگو درباره‌ی پاسخش به یک پرسش کاربرگ است. به پیام او پاسخ بده: روشن، گرم و کوتاه (حداکثر پنج جمله)، "
            "هم‌راستا با مهارت‌های ایستگاه، و اگر لازم بود یک مثال یا جمله‌ی نمونه بده. پایان پاسخ یک پرسش ملایم و کوتاه درباره‌ی "
            "همین موضوع باشد تا گفتگو ادامه پیدا کند. پرسش بعدیِ کاربرگ را نپرس و درباره‌ی رفتن به پرسش بعدی چیزی نگو.\n"
            f"\n<متن_کاربرگ>\n{(ws.source_text or '')[:3500]}\n</متن_کاربرگ>\n"
            f"\nپرسش کاربرگ: {ws.questions[i]}\nپاسخ کاربر به آن: {data['a'][i] if i < len(data['a']) else ''}\n"
            f"\nگفتگوی اخیر:\n{convo or '-'}\n\nپیام کاربر: {text}", hits)
        self.client.typing(chat_id)
        refer = False
        try:
            out = self.llm.generate(self.sys_prompt(u, st), [Msg("user", prompt)], 900)
            refer = REFER_MARK in out
            out = out.replace(REFER_MARK, "").strip() or self.m("error")
        except LLMError as e:
            log.warning("LLM failed (ws chat): %s", e)
            out = self.m("llm_error")
        chat.append({"u": text[:600], "a": out[:900]})
        data["chat"] = chat[-4:]
        self.db.set_state(chat_id, "ws_run", data)
        rows = ([[("🤝 ارتباط با مشاور", "refer:start")]] if refer else []) + [[self._ws_next_button(ws, i)], [("⏸ ادامه بعداً", "wsquit:1")]]
        self.say(chat_id, out, inline_keyboard(rows))

    def _ws_turn(self, chat_id: int, ws: Worksheet, i: int, text: str, prev: list[str]):
        """پیام کاربر هنگام انتظار برای پاسخ پرسش: پاسخ (بازخورد کوتاه) یا سؤال. ← (kind, متن، ارجاع؟)"""
        if re.fullmatch(r"[\d۰-۹٠-٩\s/.,٫]{1,8}", text):  # پاسخ عددی (نمره): بدون بازخورد، مستقیم پرسش بعد
            return "a", "", False
        u = self.db.user(chat_id)
        st = self.content.station_by_id(ws.station) or self._station(u)
        hits = self.kb.search(f"{ws.questions[i]} {text}", k=3, boost_terms=(st.keywords if st else []),
                              max_station=self.max_station(u), prefer_station=(st.order if st else None))
        recent = "\n".join(f"پرسش: {ws.questions[j]}\nپاسخ: {a or '(رد شد)'}" for j, a in enumerate(prev) if j >= len(prev) - 4)
        prompt = build_user_prompt(
            "کاربر در حال حل یک کاربرگ دوره است و پیامی فرستاده. نخست تشخیص بده پیام او «پاسخ به پرسش فعلی» است یا «سؤال/درخواست توضیح» درباره‌ی کاربرگ یا مفهومی از دوره.\n"
            "• اگر پاسخ است: خط اول فقط [[A]] باشد، سپس بازخورد کوتاه (دو تا چهار جمله): از نکته‌ی مشخصی در پاسخ قدردانی کن؛ "
            "اگر پاسخ کلی، ناقص یا خلاف مفهوم ایستگاه بود، ملایم و بدون سرزنش راهنمایی کن و در صورت نیاز یک جمله‌ی نمونه بده. "
            "بازخورد را با یک پرسش ملایم و کوتاه درباره‌ی همین پاسخ و تجربه‌ی خود کاربر تمام کن تا گفتگو ادامه پیدا کند؛ "
            "پرسش بعدیِ کاربرگ را نپرس.\n"
            "• اگر سؤال است: خط اول فقط [[Q]] باشد، سپس روشن و کوتاه پاسخ بده و با یک پرسش ملایم درباره‌ی همین موضوع تمام کن؛ پرسش‌های کاربرگ را نپرس.\n"
            f"\n<متن_کاربرگ>\n{(ws.source_text or '')[:4500]}\n</متن_کاربرگ>\n"
            f"\nپاسخ‌های اخیر:\n{recent or '-'}\n\nپرسش فعلی ({i + 1}/{len(ws.questions)}): {ws.questions[i]}\n\nپیام کاربر: {text}", hits)
        self.client.typing(chat_id)
        try:
            out = self.llm.generate(self.sys_prompt(u, st), [Msg("user", prompt)], 900)
        except LLMError as e:
            log.warning("LLM failed (ws turn): %s", e)
            return "a", "", False  # پاسخ را بدون بازخورد ثبت کن تا پیشرفت کاربر از دست نرود
        refer = REFER_MARK in out
        kind = "q" if "[[Q]]" in out else "a"
        out = out.replace(REFER_MARK, "").replace("[[Q]]", "").replace("[[A]]", "").strip()
        if not out:
            return "a", "", False
        return kind, out, refer

    def ws_skip(self, chat_id: int) -> None:
        state, data = self.db.state(chat_id)
        ws = self.content.worksheets.get(data.get("id", "")) if state == "ws_run" else None
        if not ws:
            return
        if data.get("phase") == "chat":
            return self.ws_next(chat_id)
        data["a"].append("")
        self.db.set_partial(chat_id, ws.id, data["a"])
        self._ws_next(chat_id, ws, data)

    def _ws_next(self, chat_id: int, ws: Worksheet, data: dict) -> None:
        i = len(data["a"])
        if i < len(ws.questions):
            data["i"] = i
            self.db.set_state(chat_id, "ws_run", data)
            return self._ws_ask(chat_id, ws, i)
        self.db.set_state(chat_id)
        self._ws_feedback(chat_id, ws, data["a"])

    def _ws_feedback(self, chat_id: int, ws: Worksheet, answers: list[str]) -> None:
        u = self.db.user(chat_id)
        st = self.content.station_by_id(ws.station) or self._station(u)
        qa = "\n".join(f"پرسش {i}: {q}\nپاسخ: {a or '(بدون پاسخ)'}"
                       for i, (q, a) in enumerate(zip(ws.questions, answers), 1))
        hits = self.kb.search(f"{st.name if st else ''} {ws.title} {' '.join(answers)}", k=5,
                              boost_terms=(st.keywords if st else []), max_station=self.max_station(u),
                              prefer_station=(st.order if st else None))
        src = ws.source_text or "\n".join(ws.steps)
        prompt = build_user_prompt(
            "کاربر یک کاربرگ دوره را حل کرده است. بازخورد بده: ۱) از نکته‌ی مشخصی در پاسخ‌های او قدردانی کن؛ "
            "۲) اگر کاربرگ نمره‌دهی/خودارزیابی دارد، نمره‌ها را جمع بزن و طبق راهنمای تفسیر کاربرگ، ملایم و بدون برچسب تفسیر کن؛ "
            "۳) پاسخ‌هایش را با مفاهیم و مهارت‌های همین ایستگاه تطبیق بده و یک یا دو نکته‌ی عملی و قابل‌اجرا بگو؛ "
            "۴) با یک قدم کوچک برای هفته‌ی پیش رو یا یک پرسش ملایم تمام کن. حدود ۸ تا ۱۲ جمله، به‌صورت پاراگراف‌های کوتاه.\n\n"
            f"<متن_کاربرگ>\n{src[:6000]}\n</متن_کاربرگ>\n\n{qa}", hits)
        self.client.typing(chat_id)
        try:
            out = self.llm.generate(self.sys_prompt(u, st), [Msg("user", prompt)], 1600)
        except LLMError as e:
            log.warning("LLM failed (worksheet feedback): %s", e)
            self.db.add_ws_answers(chat_id, ws.id, {"q": ws.questions, "a": answers, "feedback": ""})
            self.db.clear_partial(chat_id, ws.id)
            self.db.mark_done(chat_id, ws.station, ws.id, "done")
            return self.say(chat_id, self.m("ws_saved_no_feedback"), self._menu())
        need_refer = REFER_MARK in out
        out = out.replace(REFER_MARK, "").strip() or self.m("error")
        self.db.add_ws_answers(chat_id, ws.id, {"q": ws.questions, "a": answers, "feedback": out})
        self.db.clear_partial(chat_id, ws.id)
        self.db.mark_done(chat_id, ws.station, ws.id, "done")
        self.db.add_history(chat_id, "user", f"[کاربرگ «{ws.title}»]\n{qa}"[:3000])
        self.db.add_history(chat_id, "assistant", out)
        rows = [[("📝 تمرین بعدی", "practice:1"), ("🧭 نقشه‌ی من", "profile:1")]]
        if need_refer:
            rows.insert(0, [("🤝 ارتباط با مشاور", "refer:start")])
        self.say(chat_id, "✅ تمرین ثبت شد.\n\n" + out, inline_keyboard(rows))

    # ───────────── خلاصه‌ی ایستگاه ─────────────
    def cmd_summary(self, chat_id: int) -> None:
        u = self.db.user(chat_id)
        st = self._station(u)
        if not st:
            return self.say(chat_id, self.m("no_course"), self._menu())
        if self.locked(u, st.order):
            return self.say_locked(chat_id)
        body = self._station_text(st.order)
        if not body:
            return self.say(chat_id, self.m("summary_none"), self._menu())
        key = f"summary:{st.order}:{len(body)}"
        text = self.db.get_setting(key, "")
        if not text:
            self.client.typing(chat_id)
            prompt = ("متن کامل ایستگاه زیر را برای مخاطبی که می‌خواهد مرور کند، خلاصه کن: عنوان کوتاه، سپس بخش‌بندی روشن "
                      "(هر بخش یک تیتر کوتاه و چند خط)، مفاهیم و جمله‌های کلیدی، و در پایان «تمرین‌های این ایستگاه» در دو سه خط. "
                      "زبان ساده و گرم، حدود ۲۰ تا ۳۰ خط، بدون [[REFER]]، بدون اشاره به «متن» یا «سند».\n\n"
                      f"ایستگاه {st.order}: {st.name}\n{body[:14000]}")
            try:
                text = self.llm.generate(self.sys_prompt(u, st), [Msg("user", prompt)], 2200).replace(REFER_MARK, "").strip()
            except LLMError as e:
                log.warning("LLM failed (summary): %s", e)
                return self.say(chat_id, self.m("llm_error"), self._menu())
            if text:
                self.db.set_setting(key, text)
        self.say(chat_id, f"📄 خلاصه‌ی ایستگاه {st.order}: {st.name}\n\n{text}",
                 inline_keyboard([[("📝 تمرین امروز", "practice:1"), ("🗣 پرسش دارم", "askmore:1")]]))
