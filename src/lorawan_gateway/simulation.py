"""Compatibility entry point for the original laboratory command."""

from .lab.simulation import Simulation, main, run_demo

__all__ = ["Simulation", "main", "run_demo"]

if __name__ == "__main__":
    main()
