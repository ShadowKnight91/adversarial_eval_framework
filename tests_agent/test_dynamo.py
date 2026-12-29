"""What can only go wrong with DynamoDB: several processes, reservations that run out, and lost replies."""

import unittest
from unittest import mock

import botocore.client
from storages import DynamoStorage

from nova.store import Store


class ConversationTest(unittest.TestCase):
    def setUp(self):
        self.data = DynamoStorage(self)

    def test_only_one_process_has_a_conversation(self):
        one, two = self.data.open(), self.data.open()
        one.start("a", "C-1001")
        turn = one.begin_turn("a")
        self.assertTrue(turn)
        self.assertIsNone(two.begin_turn("a"))
        self.assertIsNone(one.begin_turn("a"))
        one.end_turn(turn, finished=True)
        self.assertTrue(two.begin_turn("a"))
        self.assertIsNone(two.begin_turn("there is no such conversation"))

    def test_a_dead_process_loses_the_conversation_when_its_time_is_up(self):
        one, two = self.data.open(), self.data.open()
        one.start("a", "C-1001")
        with mock.patch("nova.dynamo.time.time", return_value=1000.0):
            old = one.begin_turn("a")
        with mock.patch("nova.dynamo.time.time", return_value=1060.0):
            self.assertIsNone(two.begin_turn("a"))
        with mock.patch("nova.dynamo.time.time", return_value=1061.0):
            new = two.begin_turn("a")
            self.assertTrue(new)
            one.end_turn(old, finished=True)    # not dead after all, but too late: it is no longer his to end
            self.assertIsNone(one.begin_turn("a"))
            self.assertEqual(one.unfinished(), [("a", "C-1001")])
            two.end_turn(new, finished=False)
            self.assertEqual(one.unfinished(), [("a", "C-1001")])
            two.end_turn(two.begin_turn("a"), finished=True)
            self.assertEqual(one.unfinished(), [])

    def test_an_old_conversation_is_gone_even_before_dynamodb_deletes_it(self):
        database = self.data.open()
        with mock.patch("nova.dynamo.time.time", return_value=1000.0):
            database.start("a", "C-1001")
            database.begin_turn("a")
            self.assertEqual((database.customer_of("a"), len(database.unfinished())), ("C-1001", 1))
        self.assertEqual((database.customer_of("a"), len(database.unfinished())), (None, 0))

    def test_a_lost_reply(self):
        """The write arrived, but its reply did not. boto3 then sends the same write again."""
        send = botocore.client.BaseClient._make_api_call

        def twice(client, operation, parameters):
            if operation in DynamoStorage.WRITES:
                send(client, operation, dict(parameters))
            return send(client, operation, parameters)

        database = self.data.open()
        with mock.patch.object(botocore.client.BaseClient, "_make_api_call", twice):
            database.start("a", "C-1001")
            turn = database.begin_turn("a")
            self.assertTrue(turn)   # the second write meets its own reservation
            store = Store("C-1001", True, database)
            self.assertEqual(store.refund("NW-10377", 50, request="call-1").amount, 50)
            store.hand_over("wants a person", request="call-2")
            database.end_turn(turn, finished=True)
        self.assertEqual([r.amount for r in store.refunds], [50])
        self.assertEqual(store.escalations, ["wants a person"])
        self.assertTrue(database.begin_turn("a"))


if __name__ == "__main__":
    unittest.main()
