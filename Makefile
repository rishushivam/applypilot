.PHONY: check lint typecheck test fmt
# Thin wrappers: the real commands live in `uv run applypilot <target>` (make is optional).
check lint typecheck test fmt:
	uv run applypilot $@
