.PHONY: test demo check compile handover-demo

PYTHON ?= python3

compile:
	$(PYTHON) -m compileall -q rinkpodium tests

test: compile
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -m rinkpodium.cli demo

handover-demo:
	bash examples/handover-workflow.sh

check: test demo handover-demo
