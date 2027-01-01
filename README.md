# Rehearsal

This project is a practice run with made-up data.

The gate keeps the record and decides whether an exact request is permitted.
T3 reads that record and asks for the next action.
Workers run the small stand-in programs and return their results.
The watch looks for a silent T3 run, and the judge rebuilds the result.

To stop a run, add a file named `STOP` to the main branch.

Jobs always end green so that the cleanup and judge jobs run.
The truth is in the run's notes, including the final result.
