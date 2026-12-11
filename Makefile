# Stock-init VM for the Hyundai IONIQ 5 (Gen5W) head unit.   make && ./start.sh
SHELL := /bin/bash
B := build

.PHONY: all check kernel mesa vmkit mods navi emmc test run fresh down clean distclean
all: check $(B)/bzImage $(B)/vmkit.img $(B)/emmc.img
	@echo "Build complete.  Start the unit with ./start.sh"

check:
	@scripts/check_firmware.sh

kernel: $(B)/bzImage
mesa:   $(B)/mesa-kit/mesa/lib/dri/swrast_dri.so
vmkit:  $(B)/vmkit.img
navi:   $(B)/navi.stamp
emmc:   $(B)/emmc.img

$(B)/bzImage: $(wildcard kernel/*) scripts/build_kernel.sh
	scripts/build_kernel.sh
$(B)/mesa-kit/mesa/lib/dri/swrast_dri.so: $(wildcard mesa/*) scripts/build_mesa.sh
	scripts/build_mesa.sh
mods:   $(B)/mods.stamp
$(B)/mods.stamp: $(wildcard custom/*/*) scripts/build_mods.sh firmware/rootfs.tar.gz
	scripts/build_mods.sh
	@touch $@
$(B)/vmkit.img: $(B)/mesa-kit/mesa/lib/dri/swrast_dri.so $(B)/mods.stamp $(wildcard guest/*) $(wildcard guest/tools/*) scripts/build_vmkit.sh
	scripts/build_vmkit.sh
# The guard is a recipe line and not a prerequisite: it runs only when an image is in fact rebuilt,
# and neither image is out of date because the guard exists or changes.
$(B)/navi.stamp: scripts/build_navi.sh scripts/compose_emmc.sh scripts/smack_labels.py
	scripts/guard_not_running.sh
	scripts/build_navi.sh
	@touch $@
$(B)/emmc.img: firmware/rootfs.tar.gz $(B)/navi.stamp scripts/build_emmc.sh scripts/smack_labels.py
	scripts/guard_not_running.sh
	scripts/build_emmc.sh

# Unit tests and a syntax check of every shell and Python file git knows or would add.  No firmware,
# no sudo, no VM; nothing is compiled to disk (no __pycache__).
SRC = $(wildcard $(shell git ls-files -co --exclude-standard -- '*.sh' '*.py'))
test:
	PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
	@[ -n "$(strip $(SRC))" ] || { echo "!! no file list: 'make test' needs the git checkout" >&2; exit 1; }
	@for f in $(filter %.sh,$(SRC)); do bash -n "$$f" || exit 1; done
	@python3 -c 'import sys; [compile(open(f, "rb").read(), f, "exec", dont_inherit=True) for f in sys.argv[1:]]' $(filter %.py,$(SRC))
	@echo "syntax ok: $(words $(filter %.sh,$(SRC))) shell, $(words $(filter %.py,$(SRC))) Python files"

run:
	./start.sh
fresh:
	FRESH=1 ./start.sh
down:            ## release the host loop/device-mapper devices
	scripts/compose_emmc.sh down
clean: down      ## remove built images, keep downloaded sources and the GL kit
	sudo rm -rf $(B)/emmc.img $(B)/navi-stock.cow $(B)/navi-base.img $(B)/navi.base $(B)/navi.stamp $(B)/vmkit.img $(B)/vmkit-stage $(B)/initramfs* run
distclean: down
	sudo rm -rf $(B) run
