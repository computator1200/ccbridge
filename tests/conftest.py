"""Give the package a throwaway CCBRIDGE_HOME before it is imported: reader threads can outlive a
test's monkeypatched DATA dir, and would otherwise write fake sessions into the live data/."""
import os
import tempfile

os.environ["CCBRIDGE_HOME"] = tempfile.mkdtemp(prefix="ccbridge-tests-")
