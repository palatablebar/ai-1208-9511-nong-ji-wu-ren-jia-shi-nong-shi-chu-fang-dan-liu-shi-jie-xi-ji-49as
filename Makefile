.PHONY: test demo bench fuzz serve clean

PYTHON ?= python3

test:
	PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=src $(PYTHON) -m agri_prescribe_fsm.cli demo

bench:
	PYTHONPATH=src $(PYTHON) -m agri_prescribe_fsm.cli bench --items 600

fuzz:
	PYTHONPATH=src $(PYTHON) -m agri_prescribe_fsm.cli fuzz --seed 42 --iterations 40

serve:
	PYTHONPATH=src $(PYTHON) -m agri_prescribe_fsm.cli serve --host 0.0.0.0 --port 8000

clean:
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
