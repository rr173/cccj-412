.PHONY: test demo check compile handover-demo checkin-demo schedule-demo

PYTHON ?= python3

compile:
	$(PYTHON) -m compileall -q rinkpodium tests

test: compile
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -m rinkpodium.cli demo

handover-demo:
	bash examples/handover-workflow.sh

checkin-demo:
	bash examples/checkin-workflow.sh

schedule-demo:
	bash examples/schedule-workflow.sh

check: test demo handover-demo checkin-demo schedule-demo
