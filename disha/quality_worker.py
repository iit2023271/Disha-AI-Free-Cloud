"""Local CPU worker; no voice, provider keys or app DB. Inputs are immutable synthetic card snapshots."""
import sys,json
from .benchmark import evaluate
if __name__=="__main__":
    cards=json.load(sys.stdin)
    if not isinstance(cards,list):raise ValueError("Invalid snapshot")
    print(json.dumps(evaluate(cards),ensure_ascii=True,separators=(",",":")))
