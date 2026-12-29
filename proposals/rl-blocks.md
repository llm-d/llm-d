# RL Building Blocks

## Summary

This proposal was discussed in the sig-rl meeting this week and received consensus to open an incubation repository. It asks for a repository under `llm-d-incubation`, named `rl-blocks` (open to other names), to develop the building blocks of RL post-training as independent services behind standard interfaces.

It follows the [Service-Based Architecture for Open-Source RL](https://docs.google.com/document/d/1N8knCTAkw8wR4q1OXjS7P1jyP0maIyX2XtxzzuRMJ2o/edit), which splits an RL run into single-purpose blocks driven by a short algorithm program. The main product of the repository is the interfaces. For every block it defines the interface, ships one implementation, and ships a conformance suite, so that anyone can bring their own implementation.

The first block is the Rollout Worker, described in [The Rollout Worker: Architecture and Interfaces](https://docs.google.com/document/d/1lO52IS7ZE1GSD16K4atv9V6XzQdCvIcGgfpmsaAwwzs/edit). Its first part, the Trajectory Store, is implemented and would be the initial content of the repository.

## Motivation

Open-source RL post-training is shifting from short, single-turn tasks to long-horizon, multi-turn agentic workloads with tool use and sandboxed execution. Today's frameworks bundle the trainer, the inference fleet, the rollout harness, the environments and the weight sync inside one process group and one configuration tree.

That makes the first run quick and every change after it expensive:

- Components cannot evolve or ship independently.
- Swapping a serving engine means porting the weight sync glue.
- Separating trainer and sampler nodes forces a fork.
- A long agent episode is lost when the process that holds it fails.

Splitting RL into independent services behind narrow interfaces removes that coupling. An improvement to one service is delivered independently of the rest, and existing frameworks can adopt one service at a time.

### Goals

- **Ease of use:** the algorithm stays a short program that the user owns. Everything else is a service.
- **Portability:** one small interface per service, with implementations that can be swapped behind it.
- **Reliability:** a run, and each agent episode in it, survives the failure of a single component.
- **Throughput and elastic scalability:** each service scales on its own, apart from the accelerators.
- **Incremental adoption:** each block is useful alone, so existing frameworks adopt one seam at a time.
- **Standard interfaces:** every block has a versioned interface, a written specification and a conformance suite.

### Non-Goals

- A new RL framework. Training algorithms, losses and the order of steps stay in the user's program.
- Changes to the llm-d router or to model servers. The blocks reach inference through llm-d.
- A sandbox runtime. The Environment block is an interface over existing runtimes.
- All blocks at once. The repository starts with the Rollout Worker.

## Proposal

Create `llm-d-incubation/rl-blocks`.

### What a block is

Every block in the repository has the same parts.

| Part | What it is |
| :--- | :--- |
| **Interface** | The calls and messages, as a versioned API |
| **Specification** | What a conforming implementation must do, as numbered requirements. It names no implementation |
| **Conformance suite** | A program that takes the address of any implementation and checks it against the requirements |
| **Implementations** | More than one that passes the suite. One needs no outside infrastructure, so that anyone can run the block in a test |
| **Implementing guide** | How to build your own implementation and prove that it conforms |

### The blocks

The architecture defines the following blocks, driven by the user's algorithm program.

| Block | Role |
| :--- | :--- |
| **Rollout Worker** | Runs agent episodes and keeps a durable record of them until a trainer claims them |
| **Trajectory Store** | The durable part of the Rollout Worker. It saves every turn of every episode |
| **Environment** | One isolated sandbox per episode |
| **Reward Service** | Scores the outcome of an episode or a group |
| **Task Source** | Serves the stream of tasks |
| **Trainer** | Holds the weights and the optimizer, and runs training steps |
| **Inference** | Serves the model for rollouts. This is llm-d |
| **Weight Transfer** | Moves each new weight version from the trainer to the engines |
| **Experiment Coordinator** | Provisions the blocks and starts a run |

### Starting point

The repository starts with the Rollout Worker, and within it the Trajectory Store, which is implemented. The other blocks follow one at a time, each with its interface proposed and reviewed before it is built. The interfaces of the Rollout Worker are in [The Rollout Worker: Architecture and Interfaces](https://docs.google.com/document/d/1lO52IS7ZE1GSD16K4atv9V6XzQdCvIcGgfpmsaAwwzs/edit).

## Alternatives

- **Build inside one framework:** each framework would keep its own store and recovery logic, and none of it would be reusable.
- **One repository per block:** the blocks share one standard, one build and one set of review rules. One repository keeps those in a single place while the interfaces are still changing.
