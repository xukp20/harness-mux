from . import claude, codex, dsh, gemini, pi


ADAPTERS = {adapter.name: adapter for adapter in (codex.adapter, claude.adapter, gemini.adapter, pi.adapter, dsh.adapter)}
