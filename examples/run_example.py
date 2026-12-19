#!/usr/bin/env python3
"""LemWeather worked example — a synthetic run anyone can reproduce.

Uses a generic downtown Tampa address and the July 10, 2026 storm
(a matter of public record; the same storm shown in ../demo/).
No client data. Needs internet access to the public archives
(IEM / NWS / NOAA). Python 3, standard library only.

Run:  python3 examples/run_example.py
Out:  prints the fact count, then the top facts, then the verdict
      layer's ranking for the window.
"""
import json
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import claim_engine
import weather_verdict

QUERY = {
    "address": "100 N Tampa St, Tampa, FL 33602",   # synthetic example address
    "dol": "2026-07-10",                            # date of loss being tested
    "lookback": 2,                                  # days before the DOL to scan
    "lookahead": 2,                                 # days after the DOL to scan
    "radius": 25,                                   # station/report search radius, miles
    "peril": "wind",
    "client": "", "claim": "", "carrier": "", "policy": "", "denial": "",
}

def main():
    facts = claim_engine.build(QUERY, progress=lambda m: print(" ...", m))
    print(f"\nFACTS: {len(facts.get('facts', []))} | ERRORS: {facts.get('errors')}")
    for f in facts.get("facts", [])[:10]:
        print("-", f.get("text", str(f))[:160])
    verdict = weather_verdict.analyze(facts, claimed_dol=QUERY["dol"],
                                      damage_side="North", insured_account="")
    print("\nVERDICT LAYER — top candidate:")
    top = verdict.get("top") or {}
    print(json.dumps(top, indent=1)[:400])
    print("CONTESTED:", verdict.get("contested"))

if __name__ == "__main__":
    main()
