.PHONY: test demo check compile

PYTHON ?= python3

compile:
	$(PYTHON) -m compileall -q rinkpodium tests

test: compile
	$(PYTHON) -m unittest discover -s tests -v

demo:
	$(PYTHON) -m rinkpodium.cli demo

check: test demo
