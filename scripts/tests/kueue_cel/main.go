package main

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/google/cel-go/cel"
	"k8s.io/apiserver/pkg/cel/library"
)

type Expression struct {
	Name       string `json:"name"`
	Expression string `json:"expression"`
}
type Case struct {
	Name      string `json:"name"`
	Object    any    `json:"object"`
	OldObject any    `json:"oldObject"`
	Request   any    `json:"request"`
	Allowed   bool   `json:"allowed"`
	Skipped   bool   `json:"skipped"`
}
type Input struct {
	Variables       []Expression `json:"variables"`
	Validations     []Expression `json:"validations"`
	Cases           []Case       `json:"cases"`
	MatchConditions []Expression `json:"matchConditions"`
}

func main() {
	for _, path := range os.Args[1:] {
		raw, err := os.ReadFile(path)
		must(err)
		var inputs []Input
		if raw[0] == '[' {
			must(json.Unmarshal(raw, &inputs))
		} else {
			var in Input
			must(json.Unmarshal(raw, &in))
			inputs = []Input{in}
		}
		for _, in := range inputs {
			run(in)
		}
	}
}

func run(in Input) {
	env, err := cel.NewEnv(
		cel.HomogeneousAggregateLiterals(),
		cel.ASTValidators(cel.ValidateHomogeneousAggregateLiterals()),
		cel.Variable("object", cel.DynType),
		cel.Variable("oldObject", cel.DynType),
		cel.Variable("request", cel.DynType),
		cel.Variable("variables", cel.DynType),
		library.Lists(),
		library.Quantity(),
	)
	must(err)
	eval := func(expr string, vars map[string]any) any {
		ast, issues := env.Compile(expr)
		if issues.Err() != nil {
			panic(issues.Err())
		}
		prog, err := env.Program(ast)
		must(err)
		value, _, err := prog.Eval(vars)
		must(err)
		return value.Value()
	}
	for _, test := range in.Cases {
		derived := map[string]any{}
		vars := map[string]any{"object": test.Object, "oldObject": test.OldObject, "request": test.Request, "variables": derived}
		matched := true
		for _, condition := range in.MatchConditions {
			if eval(condition.Expression, vars) != true {
				matched = false
			}
		}
		if matched == test.Skipped {
			panic(fmt.Sprintf("%s matched=%v skipped=%v", test.Name, matched, test.Skipped))
		}
		if !matched {
			fmt.Println("PASS:", test.Name)
			continue
		}
		for _, v := range in.Variables {
			derived[v.Name] = eval(v.Expression, vars)
		}
		allowed := true
		for _, v := range in.Validations {
			if eval(v.Expression, vars) != true {
				allowed = false
			}
		}
		if allowed != test.Allowed {
			panic(fmt.Sprintf("%s allowed=%v expected=%v", test.Name, allowed, test.Allowed))
		}
		fmt.Println("PASS:", test.Name)
	}
}
func must(err error) {
	if err != nil {
		panic(err)
	}
}
