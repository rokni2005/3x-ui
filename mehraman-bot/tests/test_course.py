import json

import yaml
from test_bot import cb, env, msg, onboard  # noqa: F401  (env = fixture)

from mehraman_bot.content import Content


def add_station_text(bot, client, order, text):
    bot.handle_update(cb(1, f"adm:stt:{order}:r"))
    bot.handle_update(msg(1, text))
    bot.handle_update(cb(1, "adm:accsave"))


def test_locked_station_for_unpaid_and_paid_grant(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    bot.handle_update(cb(5, "st:6"))
    assert bot.db.user(5)["station_order"] == 3
    assert "دوره‌ی کامل" in client.last(5)[1]
    bot.handle_update(cb(1, "adm:paidadd"))
    bot.handle_update(msg(1, "5"))
    assert bot.db.user(5)["paid"] == 1
    assert any("دسترسی دوره‌ی کامل شما فعال" in s[1] for s in client.sent if s[0] == 5)
    bot.handle_update(cb(5, "st:6"))
    assert bot.db.user(5)["station_order"] == 6
    bot.handle_update(cb(1, "adm:paiddel"))
    bot.handle_update(msg(1, "5"))
    assert bot.db.user(5)["paid"] == 0


def test_paid_content_hidden_from_free_users(env):
    bot, client, llm = env
    onboard(bot, 1, station=2)
    add_station_text(bot, client, 6, "صندوق پستی راز طلایی پیام: همیشه قبل از ارسال، پیام را یک بار دیگر بخوانید.")
    assert (bot.cfg.knowledge_dir / "station-06.md").exists()
    assert bot.kb.sources["station-06.md"]["station"] == 6
    free = bot.kb.search("راز طلایی پیام", max_station=5)
    full = bot.kb.search("راز طلایی پیام", max_station=999)
    assert not free and full
    onboard(bot, 5, station=3)
    bot.handle_update(msg(5, "راز طلایی پیام چیست"))
    ref = llm.calls[-1][1][-1].content.split("<مواد_مرجع>")[1].split("</مواد_مرجع>")[0]
    assert "همیشه قبل از ارسال" not in ref
    assert "قفل" in llm.calls[-1][0]  # نقشه‌ی دوره و یادداشت قفل در پرامپت سیستمی


def test_question_always_goes_to_model_with_outline(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    bot.handle_update(msg(5, "گفتم از دستت ناراحت شدم و همسرم عصبانی شد، چه کنم؟"))
    assert llm.calls and "نقشه‌ی دوره" in llm.calls[-1][0]
    assert client.last(5)[1] == "پاسخ آزمایشی"


def test_station_text_append_and_edit_name(env):
    bot, client, llm = env
    onboard(bot, 1, station=2)
    add_station_text(bot, client, 3, "بخش یک")
    bot.handle_update(cb(1, "adm:stt:3:a"))
    bot.handle_update(msg(1, "بخش دو"))
    bot.handle_update(cb(1, "adm:accsave"))
    body = (bot.cfg.knowledge_dir / "station-03.md").read_text(encoding="utf-8")
    assert "بخش یک" in body and "بخش دو" in body and "station: 3" in body
    bot.handle_update(cb(1, "adm:stn:3"))
    bot.handle_update(msg(1, "چراغ نو | زیرعنوان نو"))
    assert bot.content.default_course.by_order(3).name == "چراغ نو"
    assert Content(bot.cfg.content_dir).default_course.by_order(3).subtitle == "زیرعنوان نو"
    bot.handle_update(cb(1, "adm:stnew"))
    bot.handle_update(msg(1, "ایستگاه شانزدهم | تست"))
    assert bot.content.default_course.by_order(16).level == "پیشرفته"


def test_daily_checkin_flow(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    llm.reply = "پرسش روز: امروز چه شد؟"
    bot.handle_update(cb(5, "daily:1"))
    assert bot.db.state(5)[0] == "daily" and "پرسش امروز" in client.last(5)[1]
    llm.reply = "بازخورد خوب 🌿"
    bot.handle_update(msg(5, "امروز با همسرم دعوایم شد و من ساکت شدم"))
    assert bot.db.state(5)[0] == "" and client.last(5)[1] == "بازخورد خوب 🌿"
    assert "امروز با همسرم" in llm.calls[-1][1][-1].content
    assert bot.db.total_done(5) == 1


def test_reminder_sends_daily_question(env):
    from datetime import datetime
    bot, client, llm = env
    onboard(bot, 5, station=3)
    bot.db.update_user(5, reminder_time="00:01")
    n = bot.send_due_reminders(datetime(2026, 12, 3, 12, 0, tzinfo=bot.tz))
    assert n == 1 and any("پرسش امروز" in s[1] for s in client.sent if s[0] == 5)
    assert bot.db.state(5)[0] == "daily"


def test_interactive_worksheet_run(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    d = bot.cfg.content_dir / "worksheets"
    (d / "s03-int.yaml").write_text(yaml.safe_dump({
        "id": "s03-int", "station": "s03", "title": "آزمون", "steps": [], "source_text": "متن کاربرگ آزمون",
        "questions": ["پرسش اول؟", "پرسش دوم؟"]}, allow_unicode=True), encoding="utf-8")
    bot.content.reload()
    bot.handle_update(cb(5, "wsrun:s03-int"))
    assert bot.db.state(5)[0] == "ws_run" and "(1/2)" in client.last(5)[1]
    bot.handle_update(msg(5, "پاسخ یک"))
    assert "(2/2)" not in client.last(5)[1] and "wsnext" in str(client.last(5)[2])  # پرسش بعد خودکار نمی‌آید
    bot.handle_update(cb(5, "wsnext:1"))
    assert "(2/2)" in client.last(5)[1]
    llm.reply = "بازخورد کاربرگ"
    bot.handle_update(cb(5, "wsskip:1"))
    assert "بازخورد کاربرگ" in client.last(5)[1] and bot.db.state(5)[0] == ""
    assert "s03-int" in bot.db.done_ids(5, "s03")
    q = llm.calls[-1][1][-1].content
    assert "پاسخ یک" in q and "بدون پاسخ" in q


def test_worksheet_to_questions_conversion(env):
    bot, client, llm = env
    onboard(bot, 1, station=3)
    bot.handle_update(cb(1, "adm:ws:3"))
    bot.handle_update(msg(1, "تمرین نو"))
    bot.handle_update(msg(1, "۱) موقعیت پرتکرار را بنویسید\n۲) واکنش‌تان چیست؟"))
    llm.reply = '```json\n{"purpose": "شناخت الگو", "questions": ["موقعیت پرتکرار؟", "واکنش شما؟"]}\n```'
    bot.handle_update(cb(1, "adm:wsave"))
    w = next(x for x in bot.content.worksheets.values() if x.title == "تمرین نو")
    assert w.questions == ["موقعیت پرتکرار؟", "واکنش شما؟"] and w.source_text
    assert (bot.cfg.knowledge_dir / f"ws-{w.id}.md").exists()
    # کاربر آزاد ایستگاه ۳ می‌تواند حل کند
    onboard(bot, 7, station=3)
    bot.handle_update(cb(7, f"wsrun:{w.id}"))
    assert "(1/2)" in client.last(7)[1]


def test_locked_worksheet_and_practice_for_free_user(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    bot.db.update_user(5, station_order=7)  # شبیه‌سازی کاربری که دسترسی‌اش لغو شده
    bot.handle_update(msg(5, "📝 تمرین امروز"))
    assert "دوره‌ی کامل" in client.last(5)[1]


def test_admin_settings_reminders_limit_and_messages(env):
    bot, client, llm = env
    onboard(bot, 1, station=2)
    bot.handle_update(cb(1, "adm:roa"))
    bot.handle_update(msg(1, "۲۱:۱۵"))
    assert "21:15" in bot.reminder_options()
    bot.handle_update(cb(1, "adm:rod:0"))
    assert "08:00" not in bot.reminder_options()
    bot.handle_update(cb(1, "adm:ro"))
    bot.handle_update(cb(5, "rmc:1"))  # بی‌اثر برای غیرادمین؛ فقط پایداری
    bot.handle_update(cb(1, "adm:lim"))
    bot.handle_update(msg(1, "50"))
    assert bot.q_limit() == 50
    bot.handle_update(cb(1, "adm:tg:daily_question"))
    assert bot.db.get_setting("daily_question") is False
    bot.handle_update(cb(1, "adm:me:5"))  # paid_station
    bot.handle_update(msg(1, "پیام قفل جدید"))
    assert bot.m("paid_station") == "پیام قفل جدید"
    assert Content(bot.cfg.content_dir).messages["paid_station"] == "پیام قفل جدید"
    bot.handle_update(cb(1, "adm:mr:5"))
    assert "دوره‌ی کامل" in bot.m("paid_station")
    bot.handle_update(cb(1, "adm:freemax"))
    bot.handle_update(msg(1, "7"))
    assert bot.free_max() == 7


def test_non_admin_cannot_use_new_panel_actions(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    bot.handle_update(cb(5, "adm:paidadd"))
    bot.handle_update(cb(5, "adm:stt:6:r"))
    assert bot.db.state(5)[0] == ""


def _mk_ws(bot, n=3):
    (bot.cfg.content_dir / "worksheets" / "s03-r.yaml").write_text(yaml.safe_dump({
        "id": "s03-r", "station": "s03", "title": "ادامه", "steps": [], "source_text": "متن",
        "questions": [f"پرسش {i}؟" for i in range(1, n + 1)]}, allow_unicode=True), encoding="utf-8")
    bot.content.reload()


def test_worksheet_feedback_question_and_resume(env):
    bot, client, llm = env
    onboard(bot, 5, station=3)
    _mk_ws(bot, 3)
    bot.handle_update(cb(5, "wsrun:s03-r"))
    llm.reply = "[[A]]\nآفرین، نکته‌ی خوبی بود. چه زمانی پیش می‌آید؟"
    bot.handle_update(msg(5, "پاسخ اول من"))
    assert "نکته‌ی خوبی" in client.last(5)[1] and "(2/3)" not in client.last(5)[1]
    # گفتگو درباره‌ی همان پرسش: پرسش بعد نیامد، پرسشی هم از کاربرگ نیامد
    n = len(client.sent)
    llm.reply = "ادامه‌ی گفتگو درباره‌ی عصبانیت. کجا بیشتر پیش می‌آید؟"
    bot.handle_update(msg(5, "مثلاً وقتی خسته‌ام عصبانی می‌شوم"))
    bot.handle_update(msg(5, "آره دقیقاً"))
    new = [s[1] for s in client.sent[n:] if s[0] == 5]
    assert len(new) == 2 and not any("(2/3)" in t for t in new)
    assert len(bot.db.get_partial(5, "s03-r")) == 1
    bot.handle_update(msg(5, "بعدی"))  # کلمه‌ی «بعدی» = ادامه
    assert "(2/3)" in client.last(5)[1]
    llm.reply = "[[Q]]\nیعنی اینطور است. دیگر چه؟"
    bot.handle_update(msg(5, "منظور از این پرسش چیست؟"))
    assert "(2/3)" not in client.last(5)[1] and "wsagain" in str(client.last(5)[2])  # سؤال: جلو نرفت
    assert len(bot.db.get_partial(5, "s03-r")) == 1
    bot.handle_update(msg(5, "۴"))  # پاسخ عددی بدون مدل، مستقیم پرسش بعد
    assert "(3/3)" in client.last(5)[1]
    bot.handle_update(msg(5, "📝 تمرین امروز"))  # بیرون رفتن
    assert bot.db.state(5)[0] == "" and "از پرسش 3" in str(client.last(5)[2])
    bot.handle_update(cb(5, "wsrun:s03-r"))
    assert "(3/3)" in client.last(5)[1] and "محفوظ" in client.sent[-2][1]
    bot.handle_update(cb(5, "wsfresh:s03-r"))
    assert "(1/3)" in client.last(5)[1]


def test_station_summary(env):
    bot, client, llm = env
    onboard(bot, 1, station=3)
    bot.handle_update(cb(1, "summary:1"))
    assert "هنوز" in client.last(1)[1]
    add_station_text(bot, client, 3, "مفهوم یک. مفهوم دو.")
    llm.reply = "خلاصه‌ی آزمایشی"
    bot.handle_update(cb(1, "summary:1"))
    assert "خلاصه‌ی آزمایشی" in client.last(1)[1]
    n = len(llm.calls)
    bot.handle_update(cb(1, "summary:1"))
    assert len(llm.calls) == n  # از کش
