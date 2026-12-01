"""Ordered registration of independent knowledge-writing stages."""

from .concept_stage import write as write_concepts
from .dimension_stage import write as write_dimensions
from .document_stage import write as write_documents
from .table_stage import write as write_tables
from .task_stage import write as write_tasks

STAGES = [write_tables, write_dimensions, write_documents, write_concepts, write_tasks]
