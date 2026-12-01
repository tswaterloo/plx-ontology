# PGXS build of plx_aead (deploy/pg/plx_aead/install.sh runs it; PG_CONFIG picks the server)
MODULE_big = plx_aead
OBJS = plx_aead.o
EXTENSION = plx_aead
DATA = plx_aead--1.0.sql
SHLIB_LINK += -lcrypto
PG_CONFIG ?= pg_config
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
