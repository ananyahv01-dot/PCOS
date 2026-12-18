"""
Train the ultrasound PCOM classifier.

Usage:
    python train_ultrasound.py /path/to/Ultrasound
    python train_ultrasound.py /path/to/Ultrasound --gate-only

The directory must contain `infected/` and `noninfected/` image folders.
Writes models/ultrasound_model.joblib, models/ultrasound_metrics.json and
models/ultrasound_gate.json (the "is this an ultrasound?" screen).
With --gate-only, only the gate is refitted and the classifier is untouched.
"""

import json
import sys

from app.ultrasound import fit_gate, train_and_save

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--gate-only"]
    if len(args) != 1:
        sys.exit(__doc__)
    if "--gate-only" in sys.argv:
        print(json.dumps(fit_gate(args[0]), indent=2))
    else:
        print(json.dumps(train_and_save(args[0]), indent=2))
