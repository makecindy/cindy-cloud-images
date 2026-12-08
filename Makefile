.PHONY: test
test:
	bash -n common/install-dev-tools.sh
	bash -n desktop/install-desktop.sh
	bash -n desktop/install-appearance.sh
	bash -n common/region.sh
	sh -n common/configure-host-baseline.sh
	sh -n host/host-keyring.sh
	sh -n host/install-host-dependencies.sh
	sh -n host/check-host-chromium.sh
	node --test host/test_check_host_chromium.cjs
	python3 -B -m unittest discover -s desktop -p 'test_*.py' -v
	python3 -B -m unittest discover -s host -p 'test_*.py' -v
	python3 -B -m unittest discover -s common -p 'test_*.py' -v
