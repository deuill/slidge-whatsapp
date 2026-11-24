from types import SimpleNamespace

from slidge_whatsapp.session import _format_interactive


def _interactive(**kwargs):
    fields = {"Title": "", "Subtitle": "", "Body": "", "Footer": "", "Buttons": []}
    fields.update(kwargs)
    return SimpleNamespace(**fields)


def _button(text="", url="", phone=""):
    return SimpleNamespace(Text=text, URL=url, Phone=phone)


def test_format_interactive_full():
    interactive = _interactive(
        Title="Your order is ready!",
        Subtitle="Order 123",
        Body="Come and pick it up.",
        Footer="Your shop",
        Buttons=[
            _button("I'm here", url="https://example.com/here"),
            _button("Call us", phone="+33100000000"),
            _button("Stop"),
        ],
    )

    assert _format_interactive(interactive) == (
        "*Your order is ready!*\n\nOrder 123\n\nCome and pick it up.\n\nYour shop\n\n"
        "▸ I'm here: https://example.com/here\n\n▸ Call us: +33100000000\n\n▸ Stop"
    )


def test_format_interactive_button_without_text():
    interactive = _interactive(
        Body="Body", Buttons=[_button(url="https://example.com")]
    )

    assert _format_interactive(interactive) == "Body\n\n▸ https://example.com"


def test_format_interactive_empty():
    assert _format_interactive(_interactive()) == ""
