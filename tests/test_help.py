"""Every help screen the package prints: no ADR is quoted (they are the project's notes, not the user's), and each fits
an 80-column terminal. `tn shell zsh` is checked for ADRs only: it prints shell code, not a help screen."""

import pytest

from todonauta import ask, cli, close, fausti, fausti_watch, review_gate, stats, tab, todo

WIDTH = 80


def help_of(main, argv, capsys):
    with pytest.raises(SystemExit) as stop:
        main(argv)
    assert stop.value.code == 0
    return capsys.readouterr().out


SCREENS = {
    "tn": lambda capsys: cli.build_parser().format_help(),
    "tn todo": lambda capsys: todo.build_parser().format_help(),
    **{f"tn todo {verb}": (lambda capsys, verb=verb: help_of(todo.main, [verb, "--help"], capsys)) for verb in todo.COMMANDS},
    "tn ask": lambda capsys: ask.build_parser().format_help(),
    "tn fausti": lambda capsys: fausti.build_parser().format_help(),
    "fausti_watch": lambda capsys: help_of(fausti_watch.main, ["--help"], capsys),
    "tn shell": lambda capsys: help_of(cli.main, ["shell", "--help"], capsys),
    "tn close": lambda capsys: help_of(close.main, ["--help"], capsys),
    "tn tab": lambda capsys: help_of(tab.main, ["--help"], capsys),
    "tn stats": lambda capsys: help_of(stats.main, ["--help"], capsys),
    "tn review-gate": lambda capsys: help_of(review_gate.main, ["--help"], capsys),
}


@pytest.fixture(autouse=True)
def eighty_columns(monkeypatch):
    monkeypatch.setenv("COLUMNS", str(WIDTH))  # argparse wraps to $COLUMNS - 2


@pytest.mark.parametrize("screen", SCREENS)
def test_a_help_screen_quotes_no_adr(screen, capsys):
    assert "ADR-" not in SCREENS[screen](capsys)


def test_the_shell_function_quotes_no_adr():
    assert "ADR-" not in cli.shell_function("zsh")


@pytest.mark.parametrize("screen", SCREENS)
def test_a_help_screen_fits_80_columns(screen, capsys):
    wide = [line for line in SCREENS[screen](capsys).splitlines() if len(line) > WIDTH]
    assert wide == []


def test_the_verbs_have_a_help_line_and_a_description_of_their_own(capsys):
    listing = " ".join(todo.build_parser().format_help().split())
    for verb in todo.COMMANDS:
        own = help_of(todo.main, [verb, "--help"], capsys)
        description = " ".join(own.split("\n\n")[1].split())  # the paragraph after the usage
        assert description and description in listing, verb


def test_the_usage_line_names_a_verb_instead_of_listing_all_of_them():
    usage = todo.build_parser().format_usage()
    assert usage == "usage: tn todo [-h] VERB ...\n"
