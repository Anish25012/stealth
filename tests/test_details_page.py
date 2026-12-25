"""The "Your details" page: several emails, checking them, and telling companies about them."""

import re
from datetime import timedelta

from stealth import emails
from stealth.breaches import store as breaches
from stealth.cases import engine
from stealth.cases.state import all_cases
from stealth.core import clock
from tests.test_dashboard import (  # noqa: F401
    app,
    client,
    demo,
    post,
    real,
    wait_for_job,
)

NEW = "second.address@example.test"


def opened(demo):  # noqa: F811
    return demo.store.open()


def decide(client, waiting, choice="send", ticked=None):  # noqa: F811
    """Post the follow-up page as the browser would: every pair shown, some of them ticked."""
    shown = [f"{i.case.id}|{a}" for i in waiting for a in i.addresses]
    return client.post(
        "/details/follow-up",
        data={
            "csrf": client.app.state.dashboard.csrf,
            "choice": choice,
            "shown": shown,
            "pair": shown if ticked is None else ticked,
        },
    )


def add(client, kind, value):  # noqa: F811
    return post(client, "/details/add", kind=kind, value=value)


def test_the_page_lists_everything_and_is_linked_from_settings(client, demo):  # noqa: F811
    assert 'href="/details"' in client.get("/settings").text
    page = client.get("/details").text
    with opened(demo) as profile:
        person = profile.person()
    for value in [person.display_name, *person.emails, *person.addresses, *person.phones]:
        assert value in page
    assert "Letters are sent from this address" in page
    for label in ("Add another email", "Add another name", "Add another address"):
        assert label in page


def test_more_than_three_emails_can_be_added_and_none_is_lost(client, demo):  # noqa: F811
    extra = [f"box{n}@example.test" for n in range(5)]
    for address in extra:
        assert add(client, "email", address).status_code == 303
    with opened(demo) as profile:
        assert profile.person().emails[-5:] == extra
        assert len(profile.person().emails) >= 6
        states = {s.address: s.state for s in emails.statuses(profile)}
    assert all(states[a] == "unverified" for a in extra)
    assert client.get("/details").text.count("Not verified") >= 5


def test_names_addresses_and_phones_can_be_added_changed_and_removed(client, demo):  # noqa: F811
    assert add(client, "phone", "020 7946 0999").headers["location"] == "/details?note=added"
    assert add(client, "address", "9 New Road, Leeds LS1 1AA").status_code == 303
    assert add(client, "name", "Alex Sample").status_code == 303
    done = post(client, "/details/change", kind="phone", old="020 7946 0999", value="020 7946 0111")
    assert done.headers["location"] == "/details?note=changed"
    with opened(demo) as profile:
        person = profile.person()
        assert "020 7946 0111" in person.phones and "020 7946 0999" not in person.phones
        assert "9 New Road, Leeds LS1 1AA" in person.addresses
        assert "Alex Sample" in person.names
        assert person.names[0] == person.display_name
    gone = post(client, "/details/remove", kind="phone", old="020 7946 0111")
    assert gone.headers["location"] == "/details?note=removed"
    assert "can&#39;t be unsent" in client.get("/details?note=removed").text
    with opened(demo) as profile:
        assert "020 7946 0111" not in profile.person().phones


def test_the_same_rules_as_the_command_line_apply(client, demo):  # noqa: F811
    assert add(client, "email", "not an address").status_code == 400
    with opened(demo) as profile:
        only = profile.person().emails
        account = profile.mail_account()
    assert add(client, "email", only[0].upper()).status_code == 400  # already there
    # The address letters come from can't be removed or changed here.
    assert post(client, "/details/remove", kind="email", old=account.address).status_code == 400
    change = post(client, "/details/change", kind="email", old=account.address, value=NEW)
    assert change.status_code == 400
    with opened(demo) as profile:
        assert profile.person().emails == only
    assert post(client, "/details/name", value="  ").status_code == 400


def test_a_changed_name_signs_the_next_letter(client, demo):  # noqa: F811
    assert post(client, "/details/name", value="Alexandra Example").status_code == 303
    with opened(demo) as profile:
        person = profile.person()
        assert person.display_name == "Alexandra Example"
        assert person.names[0] == "Alexandra Example"


def test_checking_an_address_with_a_code(client, demo):  # noqa: F811
    add(client, "email", NEW)
    before = len(demo.smtp.delivered)
    sent = post(client, "/details/email/code", address=NEW)
    assert sent.headers["location"] == "/details?note=code-sent"
    message = demo.smtp.delivered[before].message
    assert NEW in str(message["To"])
    code = re.search(r"\b(\d{6})\b", message.get_content()).group(1)
    page = client.get("/details").text
    assert "Code from the email Stealth sent" in page
    assert code not in page
    wrong = "000000" if code != "000000" else "111111"
    assert (
        post(client, "/details/email/confirm", address=NEW, code=wrong)
        .headers["location"]
        .endswith("wrong-code")
    )
    assert (
        post(client, "/details/email/confirm", address=NEW, code=code)
        .headers["location"]
        .endswith("verified")
    )
    with opened(demo) as profile:
        assert {s.address: s.state for s in emails.statuses(profile)}[NEW] == "verified"
    assert "Verified" in client.get("/details").text
    # The mailbox's own address needs no code, and nobody else's address gets one.
    assert post(client, "/details/email/code", address="stranger@example.test").status_code == 400


def test_adding_an_email_offers_one_follow_up_and_never_sends_it_twice(client, demo):  # noqa: F811
    with opened(demo) as profile:
        expected = [item.case.broker_name for item in emails.missing(profile)]
        assert expected == []  # every letter so far names the only address
    added = add(client, "email", NEW)
    assert added.headers["location"] == "/details/follow-up"  # the address stays out of the URL
    with opened(demo) as profile:
        waiting = emails.missing(profile)
        assert waiting
        profile.save_settings(daily_send_limit=500)
    page = client.get("/details/follow-up").text
    for item in waiting:
        assert item.case.broker_name in page
    assert NEW in page and "nobody is sent it twice" in page
    before = len(demo.smtp.delivered)
    response = decide(client, waiting)
    wait_for_job(client, response)
    new = [d.message for d in demo.smtp.delivered[before:]]
    assert len(new) == len(waiting)
    with opened(demo) as profile:
        person = profile.person()
        for message in new:
            body = message.get_content()
            assert NEW in body and person.display_name in body
            for private in [*person.addresses, *person.phones]:
                assert private not in body
        assert emails.missing(profile) == [] and emails.queued(profile) == []
    # Asking again, or the daily check, sends nothing more.
    again = decide(client, waiting)
    assert again.headers["location"] == "/details?note=no-follow-up"
    assert len(demo.smtp.delivered) == before + len(waiting)
    assert client.get("/details/follow-up").headers["location"].startswith("/details")


def test_saying_no_sends_nothing_and_stops_asking(client, demo):  # noqa: F811
    add(client, "email", NEW)
    before = len(demo.smtp.delivered)
    with opened(demo) as profile:
        waiting = emails.missing(profile)
    assert decide(client, waiting, "skip").headers["location"] == "/details?note=no-follow-up"
    assert len(demo.smtp.delivered) == before
    with opened(demo) as profile:
        assert emails.missing(profile) == [] and emails.queued(profile) == []
    assert "written to before you added" not in client.get("/details").text


def test_follow_ups_keep_to_the_daily_limit(client, demo):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        waiting = emails.missing(profile)
        used = engine.sent_today(profile, engine.jurisdiction_of(profile))
        profile.save_settings(daily_send_limit=used + 1)
    assert len(waiting) > 1
    before = len(demo.smtp.delivered)
    response = decide(client, waiting)
    wait_for_job(client, response)
    assert len(demo.smtp.delivered) == before + 1
    with opened(demo) as profile:
        assert len(emails.queued(profile)) == len(waiting) - 1
    assert "waiting for the next daily check" in client.get("/details").text


def test_removing_an_email_drops_its_queued_follow_ups(client, demo):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        waiting = emails.missing(profile)
        emails.queue(profile, [i.case.id for i in waiting], actor="you")
        assert emails.queued(profile)
    assert post(client, "/details/remove", kind="email", old=NEW).status_code == 303
    with opened(demo) as profile:
        assert NEW not in profile.person().emails
        assert emails.queued(profile) == []


def test_previews_and_breach_checks_use_the_new_list(client, demo):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        assert NEW in breaches.addresses(profile)
        draft = next((c for c in all_cases(profile.conn) if c.status.value == "draft"), None)
        if draft is not None:
            assert NEW in engine.draft_letter(profile, draft).get_content()
    if draft is not None:
        assert NEW in client.get("/approve").text


def test_setup_has_one_row_for_each_email_and_a_button_for_more(client):  # noqa: F811
    post(client, "/setup/who", **{"for": "me"})
    page = client.get("/setup/details").text
    assert page.count('name="email"') == 1 and "Add another email" in page
    more = client.post(
        "/setup/details",
        data={
            "csrf": client.app.state.dashboard.csrf,
            "name": "Sam Sample",
            "country": "GB",
            "email": ["sam@example.test", "sam.old@example.test"],
            "more": "email",
        },
    )
    assert more.status_code == 200
    assert more.text.count('name="email"') == 3
    assert 'value="sam@example.test"' in more.text and 'value="sam.old@example.test"' in more.text
    done = client.post(
        "/setup/details",
        data={
            "csrf": client.app.state.dashboard.csrf,
            "name": "Sam Sample",
            "country": "GB",
            "email": ["sam@example.test", "", "sam.old@example.test", "sam.third@example.test"],
        },
    )
    assert done.status_code == 303
    person = client.app.state.setup_drafts["current"].person
    assert person.emails == ["sam@example.test", "sam.old@example.test", "sam.third@example.test"]


def test_approval_covers_only_the_addresses_the_page_showed(client, demo):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        shown = emails.missing(profile)
        profile.save_settings(daily_send_limit=500)
    add(client, "email", "added.in.another.tab@example.test")  # after the page was opened
    before = len(demo.smtp.delivered)
    wait_for_job(client, decide(client, shown))
    bodies = [d.message.get_content() for d in demo.smtp.delivered[before:]]
    assert len(bodies) == len(shown)
    assert all(NEW in body and "another.tab" not in body for body in bodies)
    with opened(demo) as profile:
        left = emails.missing(profile)  # the later address is still to be asked about
        assert {a for item in left for a in item.addresses} == {"added.in.another.tab@example.test"}
    assert "added.in.another.tab@example.test" in client.get("/details/follow-up").text


def test_a_made_up_pair_is_never_sent(client, demo):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        waiting = emails.missing(profile)
        settled = emails.settled_without(profile)
    forged = [f"{i.case.id}|{NEW}" for i in settled] + [f"{waiting[0].case.id}|x@example.test"]
    before = len(demo.smtp.delivered)
    response = client.post(
        "/details/follow-up",
        data={
            "csrf": client.app.state.dashboard.csrf,
            "choice": "send",
            "shown": forged,
            "pair": forged,
        },
    )
    assert response.headers["location"] == "/details?note=no-follow-up"
    assert len(demo.smtp.delivered) == before


def test_a_send_cut_short_is_never_repeated(client, demo, monkeypatch):  # noqa: F811
    add(client, "email", NEW)
    with opened(demo) as profile:
        waiting = emails.missing(profile)
        emails.queue(profile, [waiting[0].case.id], actor="you")

        def stops(*_args, **_kwargs):
            raise KeyboardInterrupt  # the computer goes off after the email has left

        monkeypatch.setattr(engine, "_deliver", stops)
        transport, _mailbox = demo.mail(profile)
        try:
            emails.send_queued(profile, transport, lambda _seconds: None)
        except KeyboardInterrupt:
            profile.conn.rollback()
    monkeypatch.undo()
    clock.set_time(clock.now() + timedelta(minutes=3))
    before = len(demo.smtp.delivered)
    with opened(demo) as profile:
        assert [i.case.id for i in emails.unsure(profile)] == [waiting[0].case.id]
        assert waiting[0].case.id not in {i.case.id for i in emails.missing(profile)}
        transport, _mailbox = demo.mail(profile)
        assert emails.send_queued(profile, transport, lambda _seconds: None) == ([], [], 0)
    assert len(demo.smtp.delivered) == before
    assert "may or may not have gone" in client.get("/details").text


def test_a_paused_case_keeps_its_approved_follow_up(client, demo):  # noqa: F811
    from stealth.cases.state import Status, get_case, transition

    add(client, "email", NEW)
    with opened(demo) as profile:
        profile.save_settings(daily_send_limit=500)
        waiting = emails.missing(profile)
        case = waiting[0].case
        emails.queue(profile, [case.id], actor="you")
        paused = transition(profile.conn, case, Status.ID_REQUESTED, actor="test", reason="test")
        transport, _mailbox = demo.mail(profile)
        assert emails.send_queued(profile, transport, lambda _seconds: None)[0] == []
        assert [i.case.id for i in emails.queued(profile)] == [case.id]
        transition(profile.conn, paused, Status.SENT, actor="test", reason="test")
        sent, _failed, left = emails.send_queued(profile, transport, lambda _seconds: None)
        assert sent == [get_case(profile.conn, case.id).broker_name] and left == 0
