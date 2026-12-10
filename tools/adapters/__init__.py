# Country adapters: one package per country, one module per demand stage
# (residents, jobs, pairs). Each adapter turns that country's official
# statistics into the common demand schema in tools/adapters/common.py.
#
# SUB-13 (Colombia/DANE) is the template: every future adapter (SCB for
# Sweden, BPS + WorldPop for Indonesia, ...) copies its shape.
