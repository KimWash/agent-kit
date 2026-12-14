#!/bin/bash
cd ~/ledger
while true; do
  .venv/bin/python app.py 2>&1 | tee -a ~/ledger/ledger.log
  sleep 3
done
