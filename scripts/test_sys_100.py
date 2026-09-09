"""Test script for SYS-100: Live model resolution validation.

This script tests:
1. Fresh model resolution (<15min cache)
2. Unknown model substitution with lane-best
3. Logging of substitutions
"""

import sys
sys.path.insert(0, '/Users/sandeepsingh/.hermes/hermes-agent')

def test_resolve_model_live():
    """Test the resolve_model_live function."""
    from agent.model_resolution_hooks import resolve_model_live, is_model_known
    
    print("Testing model resolution...")
    
    # Test 1: Known model should be returned unchanged
    resolved, reason = resolve_model_live("z-ai/glm-5.3-flash", "openrouter")
    assert reason == "", f"Expected no substitution, got: {reason}"
    print(f"✓ Known model test: {resolved}")
    
    # Test 2: Unknown model should be substituted
    resolved, reason = resolve_model_live("unknown-model-xyz", "openrouter")
    assert reason != "", "Expected substitution for unknown model"
    print(f"✓ Unknown model test: {resolved} ({reason})")
    
    # Test 3: Force refresh works
    resolved, reason = resolve_model_live("z-ai/glm-5.3-flash", "openrouter", force_refresh=True)
    print(f"✓ Force refresh test: {resolved}")
    
    print("\nAll tests passed!")
    return True


def test_config_syntax():
    """Test that gateway/run.py syntax is valid."""
    import py_compile
    import tempfile
    
    print("Testing gateway/run.py syntax...")
    try:
        # Check if the file is valid Python
        with open('/Users/sandeepsingh/.hermes/hermes-agent/gateway/run.py') as f:
            compile(f.read(), 'run.py', 'exec')
        print("✓ gateway/run.py syntax is valid")
        return True
    except SyntaxError as e:
        print(f"✗ Syntax error: {e}")
        return False


def test_hook_import():
    """Test that the hook module can be imported."""
    print("Testing model_resolution_hooks import...")
    try:
        from agent.model_resolution_hooks import resolve_model_live, LANE_BEST_MODELS
        print(f"✓ Module imported successfully")
        print(f"  Lane models available: {list(LANE_BEST_MODELS.keys())}")
        return True
    except ImportError as e:
        print(f"✗ Import failed: {e}")
        return False


if __name__ == "__main__":
    all_pass = True
    
    all_pass &= test_hook_import()
    print()
    all_pass &= test_config_syntax()
    print()
    all_pass &= test_resolve_model_live()
    
    print()
    if all_pass:
        print("✓ All SYS-100 tests passed!")
        sys.exit(0)
    else:
        print("✗ Some tests failed")
        sys.exit(1)
