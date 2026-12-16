#!/usr/bin/env python3
"""Loads a model.onnx file and prints its inputs. Usage: check_model.py <path/to/model.onnx>"""
import os
import sys

import onnxruntime as ort

if len(sys.argv) != 2:
    sys.exit(__doc__)
model_path = sys.argv[1]

print(f"Checking model path: {model_path}")
if os.path.exists(model_path):
    print("Model file found successfully!")
            
    # Initialize ONNX Runtime session 
    # (If using the vendor's specialized execution provider like KyExecutionProvider, include it in providers)
    providers = ["CPUExecutionProvider"]
    if "KyExecutionProvider" in ort.get_available_providers():
        providers.insert(0, "KyExecutionProvider")

    print(f"Loading session with providers: {providers}")
    session = ort.InferenceSession(model_path, providers=providers)
                                                    
    print("Model loaded successfully into ONNX Runtime!")
    print("Inputs:")
    for input_node in session.get_inputs():
        print(f"  - Name: {input_node.name}, Shape: {input_node.shape}, Type: {input_node.type}")
else:
    print(f"Model path not found: {model_path}")
