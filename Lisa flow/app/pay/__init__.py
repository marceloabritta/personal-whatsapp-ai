"""Payments — "@lisa pay this".

She works out what he was asked to pay (how much, to which pix key), asks his bank's WhatsApp
assistant to start the pix, and forwards the receipt to the chat he called her in. The bank's own
confirmation button and card password are his: nothing here presses or types them.

  bank.py   reading and writing the bank's chat: amounts, pix keys, its summary and its receipt
  store.py  the record of each payment, which outlives the chat's thread and a restart
  desk.py   what happens outside a turn: the bank's chat, the notes to him, the sweeper
"""
