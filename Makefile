# Make-like synchronization (design §7.8).
#   make <flow>        bring the flow's target up to date: NOOP if nothing changed, otherwise show the plan,
#                      ask for approval (interactive), apply and verify       e.g.  make fs_to_cle
#   make plan-<flow>   dry-run only (reads, computes the delta, writes nothing)
#   make status        dependency graph: versions, definition / parameter changes, pending keys
#   make validate | compile | test
# Every flow in configs/flows is a target; nothing here is specific to one application.
# Non-interactive approval of a reviewed plan:  make <flow> APPROVE=<plan-hash prefix>
PY ?= $(subst \,/,$(LOCALAPPDATA))/dejima/venv/Scripts/python.exe
DEJIMA = "$(PY)" -m dejima
export PYTHONPATH := src
export PYTHONDONTWRITEBYTECODE := 1
export PYTHONIOENCODING := utf-8

FLOWS := $(basename $(notdir $(wildcard configs/flows/*.yaml)))

.PHONY: $(FLOWS) status validate compile test

$(FLOWS):
	$(DEJIMA) sync --flow $@ $(if $(APPROVE),--approve $(APPROVE))

plan-%:
	$(DEJIMA) sync --flow $* --dry-run

status:
	$(DEJIMA) status

validate:
	$(DEJIMA) validate

compile:
	$(DEJIMA) compile

test:
	"$(PY)" -m pytest -q -p no:cacheprovider
