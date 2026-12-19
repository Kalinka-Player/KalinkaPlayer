import os

# onnxruntime uploads usage telemetry to Microsoft unless this is set before it
# loads. Set here, so every Kalinka process and its workers inherit it, and
# forced, so nothing outside can turn it back on.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
