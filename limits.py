import threading

# Imported once per server process, shared across Streamlit sessions.
JOB_SEMAPHORE = threading.BoundedSemaphore(1)
