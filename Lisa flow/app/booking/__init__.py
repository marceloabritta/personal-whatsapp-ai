"""Booking for him — "@lisa find a time for me and Felipe".

She reads his calendar, chooses three times herself (the model's judgment, not a rule in code),
offers them in the chat with that person, and waits up to days for the answer. Code keeps only
what code is sure of: a booking's record (`store.Bookings`), the dispatcher's hold on the chat
while she waits (`hold.DispatcherHold`), the hard checks on what she offers (`checks`), and a log
of why she chose each time and how it turned out (`booking_decisions`), so the choices that keep
coming back can be written into code later.

The skill itself lives with the others (skills/booking.py); the relevance gate that keeps her
quiet while she waits is a node (nodes/booking_gate.py)."""
