# Contributing to pi-view

Bug reports, test results from other hardware and pull requests are all welcome. The
[to do list](README.md#to-do) shows what still needs testing or building.

## Report a problem

[Open an issue](https://github.com/konetzed/pi-view/issues) and say which version you run (`pi-view status`),
which Pi, what you did and what happened.

A debug bundle helps: **Create debug bundle** on the page, or `pi-view debug`. It replaces stream addresses,
keys, IP addresses and host names with labels. It also holds `cameras.txt` with your camera names; use
`pi-view debug --no-names` to leave them out. Look through a bundle before you attach it. Do not post
`streams.json` or the player logs from your Pi: they let anyone on your network watch your cameras.

Security problems go [to a private report](SECURITY.md), not an issue.

## Send a change

1. For anything bigger than a small fix, open an issue first so we can agree on it. That saves you work.
2. Fork the repository and make a branch. Send a pull request against `main`.
3. Run the tests and say that they passed. Nothing runs them on a pull request for you.
4. Say what you tried on a real Pi or TV, and what only ran in the tests.

```bash
python3 -m unittest discover -s tests
```

The tests take about 10 minutes and need Linux (or WSL) and `openssl`, but no Pi. On Windows, turn off git's
line-ending conversion, or the shell scripts break.

Do not change `VERSION`; releases are made by the maintainer.

## Working with Claude Code or another assistant

[`CLAUDE.md`](CLAUDE.md) holds the layout of the code and the rules a change has to keep. Claude Code reads it
by itself; point other tools at it. It is worth reading if you work by hand, too.

## License

pi-view is licensed under the [GNU AGPL v3.0](LICENSE), version 3 only. By sending a change you agree that it
is licensed the same way, and that it is yours to give.
