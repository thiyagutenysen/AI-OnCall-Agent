import hashlib
import math
import re

import yaml

from oncall import runbooks, settings


def test_chunks_carry_their_runbook_title():
    chunks = runbooks.load_chunks(settings.RUNBOOKS_DIR)
    assert len(chunks) > 30
    lag = next(c for c in chunks if c["id"] == "kafka-consumer-lag#2")
    assert lag["title"] == "KafkaConsumerLagHigh"
    assert lag["text"].startswith("# KafkaConsumerLagHigh\nalerts: KafkaConsumerLagHigh")
    assert "## Check" in lag["text"]


def test_camel_case_names_also_match_their_words():
    found = runbooks.tokens("HighErrorRate OOMKilled")
    assert {"higherrorrate", "high", "error", "rate", "oomkilled", "oom", "killed"} <= set(found)


def test_every_alert_rule_finds_its_own_runbook():
    values = yaml.safe_load((settings.ROOT / "deploy" / "demo-values.yaml").read_text())
    groups = values["prometheus"]["serverFiles"]["alerting_rules.yml"]["groups"]
    index = runbooks.RunbookIndex(embeddings="none")
    for rule in (r for g in groups for r in g["rules"]):
        # the summary the way prometheus fills it in, like "main in email-5c8b is not ready"
        summary = re.sub(r"{{[^}]*}}", "x", rule["annotations"]["summary"])
        best = index.search(f"{rule['alert']} {summary}", hits=1)[0]
        # one runbook can cover a few alerts, it says which on its "alerts:" line
        assert (
            f" {rule['alert']}" in best["text"].split("\n")[1]
        ), f"{rule['alert']} found {best['id']}"


class HashEmbeddings:
    # a stand-in for the real embedding model: a bag of words hashed into 64 numbers, so texts
    # that share words get vectors that point the same way
    def __call__(self, input):
        return [self.vector(text) for text in input]

    def vector(self, text):
        numbers = [0.0] * 64
        for word in runbooks.tokens(text):
            numbers[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1
        length = math.sqrt(sum(n * n for n in numbers)) or 1.0
        return [n / length for n in numbers]

    def embed_query(self, input):
        return self(input)

    def embed_documents(self, input):
        return self(input)

    @staticmethod
    def name():
        return "hash-test"

    def is_legacy(self):
        return False

    def default_space(self):
        return "cosine"

    def supported_spaces(self):
        return ["cosine", "l2", "ip"]

    def get_config(self):
        return {}

    @staticmethod
    def build_from_config(config):
        return HashEmbeddings()


def test_vectors_and_keywords_are_fused(tmp_path):
    index = runbooks.RunbookIndex(index_dir=tmp_path, embedding_function=HashEmbeddings())
    assert index.collection is not None
    assert index.collection.count() == len(index.chunks)
    found = index.search("KafkaConsumerLagHigh consumer group behind", hits=3)
    assert found[0]["runbook"] == "kafka-consumer-lag"
    # a second index over the same runbooks reuses the stored vectors
    again = runbooks.RunbookIndex(index_dir=tmp_path, embedding_function=HashEmbeddings())
    assert again.collection.name == index.collection.name
