.PHONY: check lint typecheck test fmt eval
# Thin wrappers: the real commands live in `uv run applypilot <target>` (make is optional).
check lint typecheck test fmt:
	uv run applypilot $@

# Live: calls the real model APIs and costs money. Not part of `make check`.
eval:
	uv run applypilot eval run
