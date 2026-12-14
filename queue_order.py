"""Порядок участников при публикации результатов."""

from random import shuffle


def arrange_queue(users, admin_id, position):
    participants = list(users)
    if position is None or admin_id not in participants:
        shuffle(participants)
        return participants

    participants = [user for user in participants if user != admin_id]
    shuffle(participants)
    participants.insert(max(0, position - 1), admin_id)
    return participants
