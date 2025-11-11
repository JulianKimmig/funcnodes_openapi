import funcnodes as fn


try:
    from .worker import OpenapiWorker
    FUNCNODES_WORKER_CLASSES = [OpenapiWorker]
except ImportError:
    FUNCNODES_WORKER_CLASSES = []


NODE_SHELF = fn.Shelf(
    nodes=[],
    name="Funcnodes Openapi",
    description="The nodes of Funcnodes Openapi package",
    subshelves=[],
)
